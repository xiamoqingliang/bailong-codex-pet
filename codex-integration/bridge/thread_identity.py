"""Resolve a Codex thread's history keys without changing its public route."""
from __future__ import annotations

import os
import re
import time

UUID = re.compile(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}')
_PART = re.compile(r'rollout-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-(' + UUID.pattern +
                   r')_(' + UUID.pattern + r')\.jsonl(?:\.zst)?\Z')


def rollout_key(path):
    """Return only the final UUID from a rollout filename, never a directory."""
    if not isinstance(path, str):
        return None
    name = path.replace('\\', '/').rsplit('/', 1)[-1].removesuffix('.zst')
    if not name.endswith('.jsonl'):
        return None
    key = name[:-6][-36:]
    return key if UUID.fullmatch(key) else None


def state_links(state):
    """Map each segment to its unique logical owner, including archived owners.

    Only UUID-sized suffixes leave SQLite. A real thread ID always takes
    precedence over someone else's pointer. None denotes an ambiguous owner.
    """
    rows = state.execute("""
        WITH history_keys AS (
            SELECT id, CASE
                WHEN substr(rollout_path, -6) = '.jsonl' THEN substr(rollout_path, -42, 36)
                WHEN substr(rollout_path, -10) = '.jsonl.zst' THEN substr(rollout_path, -46, 36)
            END AS segment
            FROM threads
        ) SELECT id, segment FROM history_keys
    """)
    real = set()
    links = {}
    for logical, segment in rows:
        real.add(logical)
        if isinstance(segment, str) and UUID.fullmatch(segment) and segment != logical:
            links[segment] = logical if segment not in links else None
    for key in real.intersection(links):
        del links[key]
    return real, links


def current_segments(state):
    _, owners = state_links(state)
    return {logical: key for key, logical in owners.items() if logical is not None}


def _part_names(directory, depth=0):
    """Enumerate only Codex's dated directories. Never open a session file."""
    if not directory.is_dir() or directory.is_symlink() or directory.is_junction():
        return
    with os.scandir(directory) as entries:
        for entry in entries:
            match = _PART.fullmatch(entry.name)
            if match and entry.is_file(follow_symlinks=False):
                yield match.groups()
            elif depth < 3 and entry.name.isdigit() and entry.is_dir(follow_symlinks=False):
                yield from _part_names(directory / entry.name, depth + 1)


class HistorySegments:
    """Resolve rotated history segments for one reader, independently of the UI."""
    def __init__(self, home):
        self.home = home
        self._stamp = 0
        self._pointers = None
        self._parts = ()

    def resolve(self, state):
        real, owners = state_links(state)
        current = {owner: key for key, owner in owners.items() if owner is not None}
        # The state DB records only the newest segment. Older segments may
        # live in different date directories. Cache names, never message data.
        now = time.monotonic()
        if current and (current != self._pointers or now - self._stamp >= 30):
            parts = tuple(pair for folder in ('sessions', 'archived_sessions')
                          for pair in _part_names(self.home / folder))
            self._parts, self._pointers, self._stamp = parts, current, now
        for logical, key in self._parts:
            if key in real:
                continue
            if key in owners and owners[key] != logical:
                owners[key] = None
            elif logical in current:
                owners[key] = logical
        groups = {}
        for key, logical in owners.items():
            if logical is not None and owners.get(current[logical]) == logical:
                groups.setdefault(logical, []).append(key)
        for logical, keys in groups.items():
            # Visit the active segment last to prefer its copy at a boundary.
            keys.sort(key=lambda key: (key == current[logical], key))
        return groups, owners
