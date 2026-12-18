"""Generation-backed graph/read model for Embassy Explorer.

This module reads only from committed GenerationStore snapshots. It performs no
network access and does not mutate generation state.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from embassy_state.generation import GenerationStore

DATA_FILE = "embassy_data.json"
META_FILE = "embassy_meta.json"
HISTORY_FILE = "embassy_history.json"


def _norm(name: str) -> str:
    return " ".join(str(name).strip().casefold().split())


@dataclass(frozen=True)
class RegionInfo:
    name: str
    embassies: tuple[str, ...]
    status: str = "unknown"
    status_source: str | None = None
    last_seen_in_world_list: str | None = None
    inactive_since: str | None = None
    reactivated_at: str | None = None
    last_embassy_check_at: str | None = None
    last_successful_embassy_check: str | None = None
    last_error: str | None = None


@dataclass(frozen=True)
class HistoricalRelationship:
    source: str
    target: str
    currently_removed: bool
    episodes: tuple[dict[str, Any], ...] = ()


@dataclass
class GraphSnapshot:
    generation_id: int | None
    regions: dict[str, RegionInfo]
    norm_to_name: dict[str, str]
    history: dict[tuple[str, str], HistoricalRelationship] = field(default_factory=dict)

    @property
    def region_names(self) -> list[str]:
        return list(self.regions.keys())

    def resolve_name(self, query: str | None) -> str | None:
        if query is None:
            return None
        key = _norm(query)
        if not key:
            return None
        return self.norm_to_name.get(key)

    def get_region(self, name: str | None) -> RegionInfo | None:
        canonical = self.resolve_name(name)
        if canonical is None:
            return None
        return self.regions.get(canonical)

    def status_for(self, name: str) -> str:
        info = self.get_region(name)
        return info.status if info else "unknown"

    def outgoing_current(self, name: str) -> tuple[str, ...]:
        info = self.get_region(name)
        return info.embassies if info else ()

    def has_current_edge(self, source: str, target: str) -> bool:
        src = self.resolve_name(source)
        tgt = self.resolve_name(target)
        if not src or not tgt:
            return False
        tgt_key = _norm(tgt)
        return any(_norm(x) == tgt_key for x in self.regions[src].embassies)

    def edge_kind(self, source: str, target: str) -> str | None:
        src = self.resolve_name(source)
        tgt = self.resolve_name(target)
        if not src or not tgt:
            return None
        forward = self.has_current_edge(src, tgt)
        backward = self.has_current_edge(tgt, src)
        if forward and backward:
            return "mutual"
        if forward:
            return "oneway"
        return None

    def historical_for_source(self, source: str) -> list[HistoricalRelationship]:
        src = self.resolve_name(source)
        if not src:
            return []
        src_key = _norm(src)
        out = []
        for (s_key, _), rel in self.history.items():
            if s_key == src_key:
                out.append(rel)
        return out

    def historical_for_target(self, target: str) -> list[HistoricalRelationship]:
        tgt = self.resolve_name(target)
        if not tgt:
            return []
        tgt_key = _norm(tgt)
        out = []
        for (_, t_key), rel in self.history.items():
            if t_key == tgt_key:
                out.append(rel)
        return out

    def search_regions(self, query: str, limit: int = 10) -> list[str]:
        q = _norm(query)
        if not q:
            return []
        prefix: list[str] = []
        contains: list[str] = []
        for name in self.regions.keys():
            nk = _norm(name)
            if nk.startswith(q):
                prefix.append(name)
            elif q in nk:
                contains.append(name)
        return (prefix + contains)[: max(0, limit)]


def list_generation_ids(store: GenerationStore) -> list[int]:
    """Return committed generation IDs (oldest first). Read-only."""
    return [snap.generation_id for snap in store.list_generations()]


def load_graph_snapshot(
    store: GenerationStore,
    *,
    generation_id: int | None = None,
) -> GraphSnapshot:
    """Load a read-only graph snapshot from a committed generation."""
    snap = store.load_generation(generation_id) if generation_id is not None else store.load_latest()
    data = snap.read_json(DATA_FILE)
    meta = snap.read_json(META_FILE)
    history_raw = snap.read_json(HISTORY_FILE)

    if not isinstance(data, dict):
        raise ValueError("embassy_data.json must be an object mapping region -> [embassies]")
    if not isinstance(meta, dict):
        meta = {}
    if not isinstance(history_raw, dict):
        history_raw = {}

    meta_regions = meta.get("regions")
    if not isinstance(meta_regions, dict):
        meta_regions = {}

    regions: dict[str, RegionInfo] = {}
    norm_to_name: dict[str, str] = {}

    for raw_name, raw_embassies in data.items():
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        name = raw_name
        key = _norm(name)
        if not key or key in norm_to_name:
            continue
        embassies: list[str] = []
        seen: set[str] = set()
        if isinstance(raw_embassies, list):
            for item in raw_embassies:
                if not isinstance(item, str):
                    continue
                cleaned = item.strip()
                if not cleaned:
                    continue
                ek = _norm(cleaned)
                if ek in seen:
                    continue
                seen.add(ek)
                embassies.append(cleaned)
        m = meta_regions.get(name)
        if not isinstance(m, dict):
            m = {}
        regions[name] = RegionInfo(
            name=name,
            embassies=tuple(embassies),
            status=str(m.get("status") or "unknown"),
            status_source=m.get("status_source"),
            last_seen_in_world_list=m.get("last_seen_in_world_list"),
            inactive_since=m.get("inactive_since"),
            reactivated_at=m.get("reactivated_at"),
            last_embassy_check_at=m.get("last_embassy_check_at"),
            last_successful_embassy_check=m.get("last_successful_embassy_check"),
            last_error=m.get("last_error"),
        )
        norm_to_name[key] = name

    # Include metadata-only regions (if any) so status is visible/searchable.
    for raw_name, m in meta_regions.items():
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        key = _norm(raw_name)
        if key in norm_to_name:
            continue
        if not isinstance(m, dict):
            m = {}
        regions[raw_name] = RegionInfo(
            name=raw_name,
            embassies=(),
            status=str(m.get("status") or "unknown"),
            status_source=m.get("status_source"),
            last_seen_in_world_list=m.get("last_seen_in_world_list"),
            inactive_since=m.get("inactive_since"),
            reactivated_at=m.get("reactivated_at"),
            last_embassy_check_at=m.get("last_embassy_check_at"),
            last_successful_embassy_check=m.get("last_successful_embassy_check"),
            last_error=m.get("last_error"),
        )
        norm_to_name[key] = raw_name

    relationships_raw = history_raw.get("relationships")
    history: dict[tuple[str, str], HistoricalRelationship] = {}
    if isinstance(relationships_raw, dict):
        for _, rec in relationships_raw.items():
            if not isinstance(rec, dict):
                continue
            source = rec.get("source")
            target = rec.get("target")
            if not isinstance(source, str) or not isinstance(target, str):
                continue
            source = source.strip()
            target = target.strip()
            if not source or not target:
                continue
            episodes_raw = rec.get("episodes")
            episodes: list[dict[str, Any]] = []
            if isinstance(episodes_raw, list):
                for ep in episodes_raw:
                    if isinstance(ep, dict):
                        episodes.append(dict(ep))
            rel = HistoricalRelationship(
                source=source,
                target=target,
                currently_removed=bool(rec.get("currently_removed")),
                episodes=tuple(episodes),
            )
            history[(_norm(source), _norm(target))] = rel

    return GraphSnapshot(
        generation_id=snap.generation_id,
        regions=regions,
        norm_to_name=norm_to_name,
        history=history,
    )


@dataclass
class ExplorerState:
    focus: str | None = None
    expanded: list[str] = field(default_factory=list)
    history: list[str] = field(default_factory=list)

    def clone(self) -> "ExplorerState":
        return ExplorerState(focus=self.focus, expanded=list(self.expanded), history=list(self.history))


def _dedupe_names(names: Iterable[str], snapshot: GraphSnapshot) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for name in names:
        canonical = snapshot.resolve_name(name)
        if not canonical:
            continue
        key = _norm(canonical)
        if key in seen:
            continue
        seen.add(key)
        out.append(canonical)
    return out


def normalize_state(state: ExplorerState | dict | None, snapshot: GraphSnapshot) -> ExplorerState:
    if state is None:
        return ExplorerState()
    if isinstance(state, dict):
        st = ExplorerState(
            focus=state.get("focus"),
            expanded=list(state.get("expanded") or []),
            history=list(state.get("history") or []),
        )
    else:
        st = state.clone()

    focus = snapshot.resolve_name(st.focus) if st.focus else None
    expanded = _dedupe_names(st.expanded, snapshot)
    history = [n for n in _dedupe_names(st.history, snapshot) if not (focus and _norm(n) == _norm(focus))]
    if focus and focus not in expanded:
        expanded.append(focus)
    if not focus and expanded:
        focus = expanded[-1]
    return ExplorerState(focus=focus, expanded=expanded, history=history)


def select_region(state: ExplorerState | dict | None, region: str, snapshot: GraphSnapshot) -> ExplorerState:
    st = normalize_state(state, snapshot)
    canonical = snapshot.resolve_name(region)
    if not canonical:
        return st
    if st.focus and _norm(st.focus) != _norm(canonical):
        st.history.append(st.focus)
    st.focus = canonical
    if canonical not in st.expanded:
        st.expanded.append(canonical)
    return st


def back(state: ExplorerState | dict | None, snapshot: GraphSnapshot) -> ExplorerState:
    st = normalize_state(state, snapshot)
    if not st.history:
        return st
    st.focus = st.history.pop()
    if st.focus and st.focus not in st.expanded:
        st.expanded.append(st.focus)
    return st


def reset(_state: ExplorerState | dict | None = None) -> ExplorerState:
    return ExplorerState()


def build_graph(
    snapshot: GraphSnapshot,
    state: ExplorerState | dict | None,
    *,
    show_mutual: bool = True,
    show_oneway: bool = True,
    show_historical: bool = False,
    include_inactive: bool = True,
) -> dict[str, Any]:
    """Build a cumulative graph for expanded regions.

    Returns a plain dict so tests do not depend on Dash/Plotly.
    """
    st = normalize_state(state, snapshot)
    nodes: dict[str, dict[str, Any]] = {}
    edges: dict[tuple[str, str, str], dict[str, Any]] = {}

    def add_node(name: str, *, expanded: bool = False) -> None:
        canonical = snapshot.resolve_name(name) or name
        key = _norm(canonical)
        if key in nodes:
            nodes[key]["expanded"] = nodes[key]["expanded"] or expanded
            return
        info = snapshot.get_region(canonical)
        status = info.status if info else "unknown"
        if not include_inactive and status == "inactive" and not (st.focus and _norm(canonical) == _norm(st.focus)):
            return
        nodes[key] = {
            "id": canonical,
            "status": status,
            "expanded": expanded,
            "is_focus": bool(st.focus and _norm(canonical) == _norm(st.focus)),
        }

    def add_edge(source: str, target: str, kind: str) -> None:
        src = snapshot.resolve_name(source) or source
        tgt = snapshot.resolve_name(target) or target
        if not include_inactive:
            if snapshot.status_for(tgt) == "inactive" and not (st.focus and _norm(tgt) == _norm(st.focus)):
                return
            if snapshot.status_for(src) == "inactive" and not (st.focus and _norm(src) == _norm(st.focus)):
                return
        add_node(src, expanded=src in st.expanded)
        add_node(tgt, expanded=tgt in st.expanded)
        if _norm(src) not in nodes or _norm(tgt) not in nodes:
            return
        if kind == "mutual":
            a, b = sorted([_norm(src), _norm(tgt)])
            edge_key = (a, b, kind)
            src_id = nodes[a]["id"]
            tgt_id = nodes[b]["id"]
        else:
            edge_key = (_norm(src), _norm(tgt), kind)
            src_id = nodes[_norm(src)]["id"]
            tgt_id = nodes[_norm(tgt)]["id"]
        if edge_key in edges:
            return
        edges[edge_key] = {
            "source": src_id,
            "target": tgt_id,
            "kind": kind,
        }

    for name in st.expanded:
        add_node(name, expanded=True)
    if st.focus:
        add_node(st.focus, expanded=st.focus in st.expanded)

    for expanded_name in st.expanded:
        info = snapshot.get_region(expanded_name)
        if not info:
            continue
        for target in info.embassies:
            kind = snapshot.edge_kind(info.name, target)
            if kind == "mutual" and show_mutual:
                add_edge(info.name, target, "mutual")
            elif kind == "oneway" and show_oneway:
                add_edge(info.name, target, "oneway")
            elif kind is None and show_oneway:
                add_edge(info.name, target, "oneway")

        if show_historical:
            for rel in snapshot.historical_for_source(info.name):
                add_edge(rel.source, rel.target, "historical_removed" if rel.currently_removed else "historical")

    for node in nodes.values():
        node["is_focus"] = bool(st.focus and _norm(node["id"]) == _norm(st.focus))

    return {
        "generation_id": snapshot.generation_id,
        "focus": st.focus,
        "expanded": list(st.expanded),
        "nodes": list(nodes.values()),
        "edges": list(edges.values()),
    }
