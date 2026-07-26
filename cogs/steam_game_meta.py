"""Steam filtered_games_data_final.json path resolution and load.

Swarm only bind-mounts ./data -> /app/data. Host paths under GameEmbeddingData
are invisible inside the container, so the JSON must live at
data/filtered_games_data_final.json (or STEAM_GAMES_META_PATH).
"""
from __future__ import annotations

import json
import os
from typing import Any, Optional

# Keep free of discord dependency so host-side scripts can import this module.
LOG_OK = '[OK]'
LOG_WARN = '[WARN]'

STEAM_META_FILENAME = 'filtered_games_data_final.json'
_HOST_DEV_PATH = (
    '/home/okayama/matching-bot/GameEmbeddingData/'
    'LOD-multiplay-game/filtered_games_data_final.json'
)


def candidate_steam_meta_paths() -> list[str]:
    """Ordered search paths for the Steam metadata JSON."""
    paths: list[str] = []
    env = (os.environ.get('STEAM_GAMES_META_PATH') or '').strip()
    if env:
        paths.append(env)
    # Volume mount target (relative to WORKDIR=/app and absolute)
    paths.append(os.path.join('data', STEAM_META_FILENAME))
    paths.append(f'/app/data/{STEAM_META_FILENAME}')
    # Local non-Docker fallback on the shared host
    paths.append(_HOST_DEV_PATH)

    seen: set[str] = set()
    ordered: list[str] = []
    for path in paths:
        if path in seen:
            continue
        seen.add(path)
        ordered.append(path)
    return ordered


def load_steam_games_json(log_prefix: str = 'SteamMeta') -> Optional[list[dict[str, Any]]]:
    """Load filtered_games_data_final.json; return None if unavailable."""
    tried: list[str] = []
    for path in candidate_steam_meta_paths():
        tried.append(path)
        if not os.path.exists(path):
            continue
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if not isinstance(data, list):
                print(f'{log_prefix}: unexpected JSON root type from {path}')
                continue
            print(f'{LOG_OK} {log_prefix}: loaded {len(data)} titles from {path}')
            return data
        except Exception as e:
            print(f'{log_prefix}: failed to load from {path}: {e}')

    print(
        f'{LOG_WARN} {log_prefix}: {STEAM_META_FILENAME} not readable. '
        f'Tried: {", ".join(tried)}. '
        f'Copy it to data/{STEAM_META_FILENAME} '
        f'(source: GameEmbeddingData/.../{STEAM_META_FILENAME}). '
        f'LFG casual detection will use the Discord allowlist only.'
    )
    return None
