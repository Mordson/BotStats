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
from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from classifier.claude import IGNORE, ClaudeError, Verdict, ask_claude
from config import settings
from core.database import async_session, init_db
from core.game_genres import unclassified_games
from core.repositories import ActivitySessionRepository, GameClassificationRepository

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("classifier")

RUN_INTERVAL_SECONDS = 24 * 60 * 60
# Only the first run, over the whole history, should ever need more than one batch.
BATCH_SIZE = 100

Ask = Callable[[list[str]], Awaitable[dict[str, Verdict]]]


async def pending_games(session: AsyncSession, retry_uncertain: bool = False) -> list[str]:
    """Every game ever played that has no genre and that the classifier hasn't ruled on.

    With `retry_uncertain`, also the ones it was unsure about.
    """
    totals = await ActivitySessionRepository(session).top_games(limit=None)
    decided = await GameClassificationRepository(session).decided_keys(
        include_uncertain=not retry_uncertain
    )
    return [name for name, _ in unclassified_games(totals, {}) if name.lower() not in decided]


async def classify_pending(
    session: AsyncSession, ask: Ask, model: str, retry_uncertain: bool = False
) -> int:
    """Classifies all pending games, committing after each batch. Returns how many were decided."""
    pending = await pending_games(session, retry_uncertain)
    # Ends the read transaction, so none stays open while waiting for Claude.
    await session.commit()
    logger.info("%d game(s) to classify", len(pending))

    repo = GameClassificationRepository(session)
    decided = 0
    for start in range(0, len(pending), BATCH_SIZE):
        batch = pending[start : start + BATCH_SIZE]
        verdicts = await ask(batch)
        for name in batch:
            verdict = verdicts.get(name)
            if verdict is None:
                logger.warning("%r: no valid answer, will retry on the next run", name)
                continue
            genre = None if verdict.category == IGNORE else verdict.category
            if not verdict.confident:
                status = "uncertain"
            elif genre is None:
                status = "ignored"
            else:
                status = "classified"
            await repo.save(name.lower(), status, genre, model)
            logger.info("%r: %s (%s)", name, status, verdict.category)
            decided += 1
        await session.commit()
    return decided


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


async def main() -> int:
    await init_db()
    retry_uncertain = "--retry-uncertain" in sys.argv[1:]
    if retry_uncertain or "--once" in sys.argv[1:]:
        return 0 if await run_once(retry_uncertain) else 1
    while True:
        await run_once()
        await asyncio.sleep(RUN_INTERVAL_SECONDS)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
