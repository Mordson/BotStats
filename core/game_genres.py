"""
Game → genre mapping and per-genre aggregation.

Discord presence doesn't report a game's genre, so it's assigned here by hand or,
for games missing here, by the classifier service (stored in game_classifications
and passed in as `automatic`). Entries in this file always win.
Each game belongs to exactly one genre, so genre totals always add up to the
total playtime of every classified game.

Keys are what `game_key` returns for already-normalized activity names (see
`core.repositories._normalize_activity_name`) - i.e. exactly what
`ActivitySessionRepository.top_games` returns, lowercased.

Correcting the classifier or covering a game it was unsure about (see
`GET /stats/unclassified-games`): add the name to `GAME_GENRES` or `IGNORED_GAMES`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

UNCLASSIFIED = "Bez kategorii"

# Only for games that none of the other genres fit.
FALLBACK_GENRES = ("Akcja i przygoda", "Horror", "Sportowe")
GENRES = (
    "MMO", "FPS", "Survival", "Symulatory", "RPG", "MOBA", "Strategie", *FALLBACK_GENRES
)

GAME_GENRES: dict[str, str] = {
    # MMO
    "world of tanks": "MMO",
    "war thunder": "MMO",
    # FPS
    "fortnite": "FPS",
    "retrac": "FPS",  # Fortnite private server
    "s.t.a.l.k.e.r. 2 heart of chornobyl": "FPS",
    "counter-strike 2": "FPS",
    "tom clancy's ghost recon breakpoint": "FPS",
    "arena breakout infinite": "FPS",
    "call of duty black ops 7": "FPS",
    "call of duty wwii": "FPS",
    "call of duty modern warfare": "FPS",
    "battlefield 6": "FPS",
    "delta force": "FPS",
    "aim/flash trainer": "FPS",
    # Survival
    "7 days to die": "Survival",
    "starrupture": "Survival",
    "satisfactory": "Survival",
    "no man's sky": "Survival",
    "minecraft": "Survival",
    "tlauncher": "Survival",  # Minecraft launcher
    "icarus": "Survival",
    "valheim": "Survival",
    "space engineers 2": "Survival",
    # Symulatory
    "american truck simulator": "Symulatory",
    "thehunter call of the wild": "Symulatory",
    "forza horizon 6": "Symulatory",
    "assetto corsa competizione": "Symulatory",
    "cities skylines": "Symulatory",
    "universe sandbox": "Symulatory",
    # RPG
    "kingdom come deliverance": "RPG",
    "kingdom come deliverance ii": "RPG",
    "assassin's creed valhalla": "RPG",
    "horizon forbidden west": "RPG",
    "the elder scrolls v skyrim": "RPG",
    # MOBA
    "league of legends": "MOBA",
    # Strategie
    "company of heroes": "Strategie",
    "warcraft iii reign of chaos": "Strategie",
    "colonist": "Strategie",
    "dawn of discovery": "Strategie",
}

# Activities left out of genre stats entirely: Roblox (a platform, not a genre),
# non-game apps, casual games and unidentified ones. They still show up in the per-game stats.
IGNORED_GAMES: frozenset[str] = frozenset(
    {
        "roblox",
        "curseforge",
        "bongo cat",
        "stumble guys",
        "geometry dash",
        "wordle",
        "spelunky",
        "viewfinder",
        "timberman",
        "yet another zombie defense hd",
        # Not identified yet
        "echo",
        "permafrost",
        "livingforest",
        "livingbattle",
        "dino running from a furry gamesforfarm",
    }
)


@dataclass
class GenreTotal:
    genre: str
    total_seconds: int = 0
    top_games: list[tuple[str, int]] = field(default_factory=list)


TOP_GAMES_PER_GENRE = 3


def game_key(name: str) -> str:
    """The key a normalized activity name is mapped, stored and compared under."""
    return name.lower()


def genre_of(name: str, automatic: Mapping[str, str | None]) -> str | None:
    """The game's genre, `UNCLASSIFIED` if it isn't mapped, or None if it's ignored.

    `automatic` holds the classifier's decisions (key -> genre, None = ignored).
    """
    key = game_key(name)
    if key in IGNORED_GAMES:
        return None
    if key in GAME_GENRES:
        return GAME_GENRES[key]
    return automatic.get(key, UNCLASSIFIED)


def aggregate_by_genre(
    game_totals: list[tuple[str, int]], automatic: Mapping[str, str | None]
) -> list[GenreTotal]:
    """
    Groups per-game totals (name, seconds) into genres, sorted by time descending.

    Ignored games are dropped; games missing from the mapping are grouped under
    `UNCLASSIFIED`. Each genre keeps its `TOP_GAMES_PER_GENRE` most-played games.
    """
    genres: dict[str, GenreTotal] = {}
    for name, seconds in sorted(game_totals, key=lambda row: row[1], reverse=True):
        genre = genre_of(name, automatic)
        if genre is None:
            continue
        bucket = genres.setdefault(genre, GenreTotal(genre))
        bucket.total_seconds += seconds
        if len(bucket.top_games) < TOP_GAMES_PER_GENRE:
            bucket.top_games.append((name, seconds))
    return sorted(genres.values(), key=lambda g: g.total_seconds, reverse=True)


def unclassified_games(
    game_totals: list[tuple[str, int]], automatic: Mapping[str, str | None]
) -> list[tuple[str, int]]:
    """Games (name, seconds) that are neither mapped to a genre nor ignored, by time descending."""
    unmapped = [
        (name, seconds)
        for name, seconds in game_totals
        if genre_of(name, automatic) == UNCLASSIFIED
    ]
    return sorted(unmapped, key=lambda row: row[1], reverse=True)
