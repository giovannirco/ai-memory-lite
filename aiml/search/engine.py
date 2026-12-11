from __future__ import annotations

import stat
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

from aiml import pages, worklog
from aiml.brief import IGNORABLE_CODE_POINTS, escape_untrusted
from aiml.capture import list_session_ids, read_events
from aiml.config import Config
from aiml.event import Event
from aiml.native_memory import find_native_memory_dir, read_native_entries
from aiml.pages import is_expired, list_pages
from aiml.redact import Redactor
from aiml.search.authority import authority
from aiml.search.bm25 import Bm25
from aiml.search.tokenize import index_tokens, query_terms
from aiml.session_page import session_page_path
from aiml.storage import MemoryPaths

RRF_K = 60
SNIPPET_TOKENS = 24
SEARCH_RAW_MAX_BYTES = 16 * 1024 * 1024

_DROPPED_CATEGORIES = pages.HIDDEN_CATEGORIES + ("Cs",)


@dataclass(frozen=True)
class SearchHit:
    source: str
    path: str
    title: str
    kind: str
    score: float
    snippet: str


@dataclass(frozen=True)
class _Record:
    source: str
    path: str
    title: str
    kind: str
    body: str
    factor: float
    token_path: str

    def id(self) -> str:
        return self.source + ":" + self.path

    def tokens(self) -> List[str]:
        stem = self.token_path[:-3] if self.token_path.endswith(".md") else self.token_path
        return index_tokens(self.title) + index_tokens(self.body) + index_tokens(stem)


@dataclass(frozen=True)
class _SessionMatch:
    session_id: str
    value: float
    event: Event
    events: Tuple[Event, ...]


def fuse(rankings: Sequence[Sequence[str]], k: int = RRF_K) -> Dict[str, float]:
    scores: Dict[str, float] = {}
    for ranking in rankings:
        for position, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + position)
    return scores


def _agent_text(text: str, redactor: Redactor) -> str:
    printable = "".join(character for character in text if character in pages.ALLOWED_CONTROLS or (
        ord(character) not in IGNORABLE_CODE_POINTS and unicodedata.category(character) not in _DROPPED_CATEGORIES))
    return redactor.scrub(escape_untrusted(printable))


def make_snippet(text: str, terms: Sequence[str], tokens: int = SNIPPET_TOKENS) -> str:
    words = text.split()
    if not words:
        return ""
    wanted = set(terms)
    matched = [any(token in wanted for token in index_tokens(word)) for word in words]
    last_start = max(0, len(words) - tokens)
    start, best = 0, -1
    for position, is_match in enumerate(matched):
        if not is_match:
            continue
        candidate = min(max(0, position - tokens // 4), last_start)
        count = sum(matched[candidate:candidate + tokens])
        if count > best:
            start, best = candidate, count
    end = min(len(words), start + tokens)
    snippet = " ".join(words[start:end])
    if start > 0:
        snippet = "…" + snippet
    if end < len(words):
        snippet = snippet + "…"
    return snippet


def _worklog_documents(config: Config, project_key: str) -> List[Tuple[str, str, str]]:
    return worklog.read_task_entries(config, project_key)


def _page_records(paths: MemoryPaths, project_key: str, now: datetime) -> List[_Record]:
    records: List[_Record] = []
    for page in list_pages(paths, project_key):
        if is_expired(page, now):
            continue
        factor = authority(page.kind().strip().lower(), page.tier().strip().lower(), page.pinned(), page.tags())
        records.append(_Record("page", page.path, page.title(), page.kind(), page.body, factor, page.path))
    return records


def _records(paths: MemoryPaths, config: Config, project_key: str, now: datetime,
             repo_root: Optional[Path]) -> List[_Record]:
    records = _page_records(paths, project_key, now)
    if repo_root is not None:
        memory_dir = find_native_memory_dir(repo_root, config)
        if memory_dir is not None:
            for path, title, body in read_native_entries(memory_dir):
                relative = Path(path).relative_to(memory_dir).as_posix()
                records.append(_Record("native", path, title, "native", body, 1.0, relative))
    for path, title, body in _worklog_documents(config, project_key):
        records.append(_Record("worklog", path, title, "worklog", body, 1.0, path))
    return records


def _page_list(records: Sequence[_Record], terms: Sequence[str]) -> List[Tuple[float, _Record]]:
    if not records:
        return []
    scores = Bm25([record.tokens() for record in records]).scores(terms)
    ranked = [(score * record.factor, record) for score, record in zip(scores, records) if score > 0]
    return sorted(ranked, key=lambda item: (-item[0], item[1].path))


def _linked_raw_folder(paths: MemoryPaths, project_key: str) -> bool:
    local = paths.root / "local"
    return any(folder.is_symlink() for folder in (local, local / "raw", local / "raw" / project_key))


def _raw_file_size(raw_dir: Path, session_id: str) -> Optional[Tuple[int, int]]:
    try:
        info = (raw_dir / (session_id + ".jsonl")).lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return info.st_mtime_ns, info.st_size


def _budgeted_session_ids(paths: MemoryPaths, project_key: str) -> List[str]:
    try:
        if _linked_raw_folder(paths, project_key):
            return []
        raw_dir = paths.raw_dir(project_key)
        session_ids = list_session_ids(paths, project_key)
    except (OSError, ValueError):
        return []
    files: List[Tuple[int, str, int]] = []
    for session_id in session_ids:
        found = _raw_file_size(raw_dir, session_id)
        if found is not None:
            files.append((found[0], session_id, found[1]))
    files.sort(key=lambda item: (-item[0], item[1]))
    chosen: List[str] = []
    used = 0
    for _, session_id, size in files:
        if used >= SEARCH_RAW_MAX_BYTES:
            break
        chosen.append(session_id)
        used += size
    return chosen


def _session_matches(paths: MemoryPaths, project_key: str, terms: Sequence[str]) -> List[_SessionMatch]:
    sessions: List[Tuple[str, List[Event]]] = []
    documents: List[List[str]] = []
    owners: List[Tuple[int, Event]] = []
    for session_id in _budgeted_session_ids(paths, project_key):
        try:
            events = read_events(paths, project_key, session_id)
        except (OSError, ValueError):
            continue
        if not events:
            continue
        for event in events:
            if event.text:
                documents.append(index_tokens(event.text))
                owners.append((len(sessions), event))
        sessions.append((session_id, events))
    if not documents:
        return []
    best: Dict[int, Tuple[float, Event]] = {}
    for score, (index, event) in zip(Bm25(documents).scores(terms), owners):
        if score > 0 and (index not in best or score > best[index][0]):
            best[index] = (score, event)
    matches = [
        _SessionMatch(sessions[index][0], value, event, tuple(sessions[index][1]))
        for index, (value, event) in best.items()
    ]
    return sorted(matches, key=lambda match: (-match.value, match.session_id))


def _voted_path(paths: MemoryPaths, project_key: str, match: _SessionMatch) -> Optional[str]:
    try:
        target = session_page_path(paths, project_key, match.events)
        return target.relative_to(paths.project_dir(project_key)).as_posix()
    except ValueError:
        return None


def _raw_hits(paths: MemoryPaths, project_key: str, matches: Sequence[_SessionMatch], terms: Sequence[str],
              limit: int, redactor: Redactor) -> List[SearchHit]:
    root = paths.root.resolve()
    hits: List[SearchHit] = []
    for match in matches[:limit]:
        raw_path = paths.raw_file(project_key, match.session_id).relative_to(root).as_posix()
        text = match.event.text or ""
        hits.append(SearchHit("raw", raw_path, "Session " + match.session_id[:8], match.event.kind.value,
                              match.value, make_snippet(_agent_text(text, redactor), terms)))
    return hits


def search(paths: MemoryPaths, config: Config, project_key: str, query: str, limit: int = 10,
           kinds: Optional[Sequence[str]] = None, now: Optional[datetime] = None,
           repo_root: Optional[Path] = None) -> List[SearchHit]:
    terms = query_terms(query)
    if not terms or limit < 1:
        return []
    moment = now if now is not None else datetime.now(timezone.utc)
    redactor = Redactor(config.redact_extra_patterns, config.redact_allowlist)
    records = _records(paths, config, project_key, moment, repo_root)
    page_list = _page_list(records, terms)
    matches = _session_matches(paths, project_key, terms)
    pages_by_path = {record.path: record for record in records if record.source == "page"}
    votes: List[Tuple[_Record, _SessionMatch]] = []
    voted: Set[str] = set()
    for match in matches:
        path = _voted_path(paths, project_key, match)
        if path is None or path not in pages_by_path or path in voted:
            continue
        voted.add(path)
        votes.append((pages_by_path[path], match))
    if not page_list and not votes:
        if kinds is not None:
            return []
        return _raw_hits(paths, project_key, matches, terms, limit, redactor)
    page_entries = [record for _, record in page_list if not (record.source == "page" and record.path in voted)]
    vote_entries = [record for record, _ in votes]
    fused = fuse([[record.id() for record in page_entries], [record.id() for record in vote_entries]])
    texts = {record.id(): record.body for record in page_entries}
    for record, match in votes:
        texts[record.id()] = match.event.text or ""
    ordered = [(record, 0) for record in page_entries] + [(record, 1) for record in vote_entries]
    ordered.sort(key=lambda item: (-fused[item[0].id()], item[1], item[0].path))
    chosen = [record for record, _ in ordered]
    if kinds is not None:
        wanted = {kind.casefold() for kind in kinds}
        chosen = [record for record in chosen if record.kind.casefold() in wanted]
    return [
        SearchHit(record.source, record.path, record.title, record.kind, fused[record.id()],
                  make_snippet(_agent_text(texts[record.id()], redactor), terms))
        for record in chosen[:limit]
    ]
