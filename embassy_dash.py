import logging
import pathlib
from typing import Any

import networkx as nx
import plotly.graph_objects as go
from dash import Dash, Input, Output, State, callback_context, dcc, html

from embassy_graph_model import (
    back,
    build_graph,
    list_generation_ids,
    load_graph_snapshot,
    normalize_state,
    reset,
    select_region,
)
from embassy_refresh_worker import RefreshWorker, read_refresh_status
from embassy_state.generation import GenerationStore, NoCommittedGenerationError

# Phase 3A UI: generation-backed, read-only. No live network calls.
# Refresh runs only when explicitly started by user actions.

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

BASE_DIR = pathlib.Path(__file__).resolve().parent
STATE_DIR = BASE_DIR / "state"

_store = GenerationStore(STATE_DIR)
_worker = RefreshWorker(STATE_DIR)
_snapshot_cache: dict[tuple[str, int | None], Any] = {}
_figure_cache: dict[tuple[Any, ...], tuple[go.Figure, str]] = {}
_layout_cache: dict[tuple[Any, ...], dict[str, tuple[float, float]]] = {}

THEME = {
    "paper": "#0f172a",
    "plot": "#0b1526",
    "text": "#e2e8f0",
    "muted": "#9fb0c9",
    "grid": "#23324a",
    "mutual": "#4ade80",
    "oneway": "#60a5fa",
    "historical": "#94a3b8",
    "historical_removed": "#f87171",
    "focus": "#fbbf24",
    "expanded": "#2dd4bf",
    "active": "#60a5fa",
    "inactive": "#64748b",
}


_generation_ids_cache: dict[str, Any] = {"signature": None, "ids": []}


def _generation_dirs_signature() -> tuple[str, ...] | None:
    """Cheap fingerprint of committed generation directories (names + mtimes).

    Validating every generation manifest is expensive (~10s+ with many
    generations). The status interval fires every 2s, so recomputing on each
    tick would saturate the dev server and starve interactive callbacks such
    as the region search. Only re-validate when the directory set changes.
    """
    try:
        gen_dir = STATE_DIR / "generations"
        if not gen_dir.is_dir():
            return ()
        entries: list[str] = []
        for path in gen_dir.iterdir():
            try:
                entries.append(f"{path.name}:{path.stat().st_mtime_ns}")
            except OSError:
                entries.append(path.name)
        return tuple(sorted(entries))
    except Exception:
        return None


def _generation_ids(*, force: bool = False) -> list[int]:
    signature = _generation_dirs_signature()
    if not force and signature is not None and signature == _generation_ids_cache["signature"]:
        return list(_generation_ids_cache["ids"])
    try:
        ids = list_generation_ids(_store)
    except Exception:
        ids = []
    _generation_ids_cache["signature"] = signature
    _generation_ids_cache["ids"] = list(ids)
    return list(ids)


def clear_generation_ids_cache() -> None:
    _generation_ids_cache["signature"] = None
    _generation_ids_cache["ids"] = []


def get_snapshot(*, generation_id: int | None = None, force: bool = False):
    """Load a committed generation snapshot (read-only).

    Cached in-process for responsiveness. Reload only when explicitly requested.

    Loading a generation is expensive (large JSON payloads), so the "latest"
    snapshot and its concrete generation ID share one cached object. Without
    this, the search/graph callbacks would each re-parse the same generation
    after startup, making the UI appear frozen (e.g. searching "walbard" looks
    like it returns nothing while the request is still loading).
    """
    if not force:
        key = ("gen", generation_id)
        if key in _snapshot_cache:
            return _snapshot_cache[key]
        if generation_id is not None:
            latest = _snapshot_cache.get(("gen", None))
            if latest is not None and latest.generation_id == generation_id:
                _snapshot_cache[key] = latest
                return latest
    snap = load_graph_snapshot(_store, generation_id=generation_id)
    _snapshot_cache[("gen", generation_id)] = snap
    _snapshot_cache[("gen", snap.generation_id)] = snap
    if generation_id is None:
        _snapshot_cache[("gen", None)] = snap
    return snap


def clear_snapshot_cache() -> None:
    _snapshot_cache.clear()
    _figure_cache.clear()
    _layout_cache.clear()


def _empty_figure(title: str, message: str = "") -> go.Figure:
    fig = go.Figure()
    fig.update_layout(
        title=dict(text=title, x=0.01, xanchor="left", font=dict(color=THEME["text"], size=18)),
        paper_bgcolor=THEME["paper"],
        plot_bgcolor=THEME["plot"],
        font=dict(color=THEME["text"], family="Segoe UI, Inter, Arial, sans-serif"),
        xaxis={"visible": False},
        yaxis={"visible": False},
        annotations=(
            [
                {
                    "text": message,
                    "xref": "paper",
                    "yref": "paper",
                    "x": 0.5,
                    "y": 0.5,
                    "showarrow": False,
                    "font": {"size": 15, "color": THEME["muted"]},
                }
            ]
            if message
            else []
        ),
        margin=dict(l=20, r=20, t=56, b=20),
    )
    return fig


def _layout_key(graph: dict[str, Any]) -> tuple[Any, ...]:
    node_ids = tuple(sorted(n["id"] for n in graph.get("nodes", [])))
    edge_ids = tuple(sorted((e["source"], e["target"], e["kind"]) for e in graph.get("edges", [])))
    return (graph.get("generation_id"), node_ids, edge_ids)


def _positions_for(graph: dict[str, Any]) -> dict[str, tuple[float, float]]:
    key = _layout_key(graph)
    cached = _layout_cache.get(key)
    if cached is not None:
        return cached

    nodes = graph.get("nodes", [])
    edges = graph.get("edges", [])
    G = nx.DiGraph()
    for node in nodes:
        G.add_node(node["id"])
    for edge in edges:
        G.add_edge(edge["source"], edge["target"], kind=edge.get("kind", "oneway"))

    if not G.nodes:
        pos = {}
    else:
        # deterministic layout; k scaled by node count for readability
        pos = nx.spring_layout(G, seed=42, k=0.8 / max(1, len(G.nodes()) ** 0.5))
        pos = {n: (float(xy[0]), float(xy[1])) for n, xy in pos.items()}

    _layout_cache[key] = pos
    # keep cache bounded
    if len(_layout_cache) > 64:
        for old_key in list(_layout_cache.keys())[: len(_layout_cache) - 64]:
            _layout_cache.pop(old_key, None)
    return pos


def _graph_to_figure(graph: dict[str, Any]) -> go.Figure:
    nodes = graph.get("nodes", [])
    edges = graph.get("edges", [])
    if not nodes:
        return _empty_figure("Embassy Network Explorer", "Select a region to begin.")

    fig_cache_key = (
        graph.get("generation_id"),
        tuple(sorted((n["id"], n.get("status"), n.get("expanded"), n.get("is_focus")) for n in nodes)),
        tuple(sorted((e["source"], e["target"], e["kind"]) for e in edges)),
    )
    cached = _figure_cache.get(fig_cache_key)
    if cached is not None:
        return cached[0]

    pos = _positions_for(graph)

    def edge_trace(kind: str, color: str, dash: str, width: float, name: str):
        xs, ys = [], []
        for e in edges:
            if e.get("kind") != kind:
                continue
            p0 = pos.get(e["source"])
            p1 = pos.get(e["target"])
            if not p0 or not p1:
                continue
            xs.extend([p0[0], p1[0], None])
            ys.extend([p0[1], p1[1], None])
        return go.Scatter(x=xs, y=ys, mode="lines", line=dict(color=color, width=width, dash=dash), hoverinfo="none", name=name, opacity=0.9)

    traces = [
        edge_trace("mutual", THEME["mutual"], "solid", 2.2, "Mutual"),
        edge_trace("oneway", THEME["oneway"], "solid", 1.6, "One-way"),
        edge_trace("historical", THEME["historical"], "dash", 1.6, "Historical"),
        edge_trace("historical_removed", THEME["historical_removed"], "dot", 2.0, "Historical (removed)"),
    ]

    node_x, node_y, texts, colors, sizes, custom = [], [], [], [], [], []
    for node in nodes:
        node_id = node["id"]
        p = pos.get(node_id, (0.0, 0.0))
        node_x.append(p[0]); node_y.append(p[1])
        status = node.get("status", "unknown")
        expanded = node.get("expanded", False)
        is_focus = node.get("is_focus", False)
        label = node_id + (" [inactive]" if status == "inactive" else "")
        texts.append(label); custom.append(node_id)
        if is_focus:
            colors.append(THEME["focus"]); sizes.append(20)
        elif expanded:
            colors.append(THEME["expanded"]); sizes.append(14)
        elif status == "inactive":
            colors.append(THEME["inactive"]); sizes.append(10)
        else:
            colors.append(THEME["active"]); sizes.append(11)

    traces.append(go.Scatter(
        x=node_x, y=node_y, mode="markers+text", text=texts, textposition="top center",
        textfont=dict(color=THEME["text"], size=11), customdata=custom,
        hovertemplate="<b>%{customdata}</b><extra></extra>",
        marker=dict(color=colors, size=sizes, line=dict(width=1.2, color="#dbe7f8"), opacity=0.95),
        name="Regions",
    ))

    focus = graph.get("focus")
    title = "Embassy Network Explorer" + (f" — focus: {focus}" if focus else "")
    fig = go.Figure(data=traces)
    fig.update_layout(
        title=dict(text=title, x=0.01, xanchor="left", font=dict(color=THEME["text"], size=18)),
        paper_bgcolor=THEME["paper"], plot_bgcolor=THEME["plot"],
        font=dict(color=THEME["text"], family="Segoe UI, Inter, Arial, sans-serif"),
        showlegend=True,
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0, bgcolor="rgba(15,23,42,0.0)", font=dict(color=THEME["muted"], size=11)),
        margin=dict(l=20, r=20, t=64, b=20),
        xaxis=dict(visible=False, showgrid=False, zeroline=False),
        yaxis=dict(visible=False, showgrid=False, zeroline=False),
        clickmode="event+select",
        hoverlabel=dict(bgcolor="#111c31", bordercolor="#35507a", font=dict(color=THEME["text"])),
        uirevision=str(graph.get("generation_id")),
    )

    if len(_figure_cache) > 64:
        for old_key in list(_figure_cache.keys())[: len(_figure_cache) - 64]:
            _figure_cache.pop(old_key, None)
    _figure_cache[fig_cache_key] = (fig, "")
    return fig


def _summary_text(graph: dict[str, Any], snapshot) -> str:
    focus = graph.get("focus")
    expanded = graph.get("expanded", [])
    nodes = graph.get("nodes", [])
    edges = graph.get("edges", [])
    lines = [
        f"Generation: {graph.get('generation_id')}",
        f"Focus: {focus or '(none)'}",
        f"Expanded regions ({len(expanded)}): {', '.join(expanded) if expanded else '(none)'}",
        f"Visible nodes: {len(nodes)} | Visible edges: {len(edges)}",
    ]
    if focus:
        info = snapshot.get_region(focus)
        if info:
            lines.append(f"Focus status: {info.status}")
            lines.append(f"Outgoing embassies: {len(info.embassies)}")
            if info.last_successful_embassy_check:
                lines.append(f"Last successful embassy check: {info.last_successful_embassy_check}")
            if info.last_embassy_check_at:
                lines.append(f"Last embassy check attempt: {info.last_embassy_check_at}")
            if info.last_seen_in_world_list:
                lines.append(f"Last seen in world list: {info.last_seen_in_world_list}")
            if info.inactive_since:
                lines.append(f"Inactive since: {info.inactive_since}")
            if info.reactivated_at:
                lines.append(f"Reactivated at: {info.reactivated_at}")
            if info.last_error:
                lines.append(f"Last error: {info.last_error}")
    return "\n".join(lines)


def _details_text(snapshot, focus: str | None) -> str:
    if not focus:
        return "Select a region to see details."
    info = snapshot.get_region(focus)
    if not info:
        return f"No details found for {focus}."
    lines = [
        f"Region: {info.name}",
        f"Status: {info.status} (source: {info.status_source or 'unknown'})",
        f"Outgoing embassies: {len(info.embassies)}",
        f"Last seen in world list: {info.last_seen_in_world_list or '(none)'}",
        f"Inactive since: {info.inactive_since or '(none)'}",
        f"Reactivated at: {info.reactivated_at or '(none)'}",
        f"Last embassy check: {info.last_embassy_check_at or '(none)'}",
        f"Last successful embassy check: {info.last_successful_embassy_check or '(none)'}",
        f"Last error: {info.last_error or '(none)'}",
        "",
        "Historical relationships (from this region):",
    ]
    rels = sorted(snapshot.historical_for_source(info.name), key=lambda r: (r.target.casefold(), str(r.currently_removed)))
    if not rels:
        lines.append("  (none)")
    else:
        for rel in rels[:50]:
            state = "currently removed" if rel.currently_removed else "currently present/history recorded"
            lines.append(f"  - {rel.source} -> {rel.target}: {state}")
            for ep in rel.episodes[-5:]:
                removed_at = ep.get("removed_at") or "(unknown)"
                restored_at = ep.get("restored_at") or "(still removed)"
                reason = ep.get("reason")
                suffix = f" reason={reason}" if reason else ""
                lines.append(f"      removed_at={removed_at} restored_at={restored_at}{suffix}")
        if len(rels) > 50:
            lines.append(f"  ... ({len(rels) - 50} more)")
    return "\n".join(lines)


def _refresh_status_pill(status: dict[str, Any] | None) -> html.Span:
    state = str((status or {}).get("state") or "unknown").lower()
    label = state if state in {"idle", "running", "succeeded", "failed"} else "unknown"
    return html.Span(label.upper(), className=f"status-pill status-{label}")


def _format_refresh_status(status: dict[str, Any] | None) -> str:
    if not status:
        return "No refresh status."
    state = status.get("state", "unknown")
    msg = status.get("message") or ""
    lines = [f"State: {state}", msg]
    if status.get("mode"):
        lines.append(f"Mode: {status.get('mode')}")
    if status.get("run_id"):
        lines.append(f"Run: {status.get('run_id')}")
    for k in ("processed", "completed", "failed"):
        if k in status and status.get(k) is not None:
            lines.append(f"{k.capitalize()}: {status.get(k)}")
    q = status.get("queue_counts") or {}
    if isinstance(q, dict) and q:
        lines.append("Queue counts: " + ", ".join(f"{k}={q[k]}" for k in ["pending", "in_progress", "failed", "completed", "total"] if k in q))
    dump = status.get("dump")
    if isinstance(dump, dict):
        lines.append(f"Dump: status={dump.get('status')} new={len(dump.get('new_regions') or [])} missing={len(dump.get('missing_regions') or [])} reappeared={len(dump.get('reappeared_regions') or [])}")
    if status.get("latest_generation_id") is not None:
        lines.append(f"Latest generation seen by refresh: {status.get('latest_generation_id')}")
    if status.get("error"):
        lines.append(f"Error: {status.get('error')}")
    lines.append("Note: start refresh explicitly; UI polling reads local status only.")
    return "\n".join(lines)


app = Dash(__name__, title="Embassy Network Explorer")
server = app.server

# Initial load is local/read-only (GenerationStore). No network calls.
try:
    _initial_snapshot = get_snapshot(generation_id=None, force=False)
    _initial_gen_ids = _generation_ids()
    _initial_status = f"Loaded generation {_initial_snapshot.generation_id} ({len(_initial_snapshot.region_names)} regions). Read-only snapshot; no live refresh on load."
    _initial_loaded_gen = _initial_snapshot.generation_id
except Exception as e:
    _initial_snapshot = None
    _initial_gen_ids = []
    _initial_status = f"Could not load committed generation: {e}"
    _initial_loaded_gen = None

_initial_refresh_status = read_refresh_status(STATE_DIR)


def _legend_item(color: str, label: str) -> html.Li:
    return html.Li([html.Span(className="legend-dot", style={"backgroundColor": color}), label])


app.layout = html.Div(className="app-root", children=[
    html.Div(className="app-header", children=[
        html.Div(children=[
            html.H1("NationStates Embassy Explorer", className="app-title"),
            html.P("Generation-backed diplomatic network atlas (Phase 3A UI polish)", className="app-subtitle"),
        ]),
        html.Div(className="header-badge", children="Read-only local snapshots"),
    ]),
    html.Div(id="load-status", className="status-bar", children=_initial_status),
    dcc.Store(id="explorer-state", data={"focus": None, "expanded": [], "history": []}),
    dcc.Store(id="loaded-generation-id", data=_initial_loaded_gen),
    dcc.Store(id="selected-generation-id", data=_initial_loaded_gen),
    dcc.Interval(id="refresh-status-interval", interval=2000, n_intervals=0, disabled=False),
    html.Div(className="card controls-card", children=[
        html.Div(className="card-header", children="Explorer Controls"),
        html.Div(className="card-body controls-grid", children=[
            html.Div(className="control-row", children=[
                dcc.Dropdown(id="region-search", options=[], placeholder="Type to search a region...", className="dropdown", style={"minWidth": "320px", "flex": "1"}, clearable=True, searchable=True),
                html.Button("Select / Expand", id="select-btn", n_clicks=0, className="btn btn-primary"),
                html.Button("Back (focus)", id="back-btn", n_clicks=0, className="btn btn-secondary"),
                html.Button("Reset", id="reset-btn", n_clicks=0, className="btn btn-ghost"),
                html.Button("Reload generation", id="reload-btn", n_clicks=0, className="btn btn-secondary"),
            ]),
            html.Div(className="control-row control-row-spread", children=[
                html.Div(className="control-group", children=[
                    html.Span("Generation", className="label"),
                    dcc.Dropdown(
                        id="generation-select",
                        options=[{"label": f"gen-{gid:06d}" + (" (latest)" if gid == (_initial_gen_ids[-1] if _initial_gen_ids else None) else ""), "value": gid} for gid in _initial_gen_ids],
                        value=_initial_loaded_gen, clearable=False, className="dropdown", style={"minWidth": "240px"},
                    ),
                ]),
                html.Div(className="control-group", children=[
                    html.Button("Start queue refresh", id="start-queue-refresh-btn", n_clicks=0, className="btn btn-secondary"),
                    html.Button("Start full refresh (dump + queue)", id="start-full-refresh-btn", n_clicks=0, className="btn btn-primary"),
                    dcc.Input(id="refresh-limit", type="number", min=1, step=1, placeholder="optional job limit", className="input input-num"),
                ]),
            ]),
            html.Div(className="control-row", children=[
                html.Span("Connections / filters", className="label"),
                dcc.Checklist(
                    id="edge-filters",
                    options=[
                        {"label": "Mutual", "value": "mutual"},
                        {"label": "One-way", "value": "oneway"},
                        {"label": "Historical", "value": "historical"},
                        {"label": "Include inactive regions", "value": "inactive"},
                    ],
                    value=["mutual", "oneway", "inactive"], inline=True, className="checklist",
                ),
            ]),
        ]),
    ]),
    html.Div(className="main-grid", children=[
        html.Div(className="card graph-card", children=[
            html.Div(className="card-header", children="Network Graph"),
            html.Div(className="graph-wrap", children=[
                dcc.Graph(id="network-graph", figure=_empty_figure("Embassy Network Explorer", "Select a region to begin."), config={"displaylogo": False, "scrollZoom": True}),
            ]),
        ]),
        html.Div(className="side-stack", children=[
            html.Div(className="card", children=[
                html.Div(className="card-header", children="Details / Legend"),
                html.Div(className="card-body", children=[
                    html.Div(className="details-meta", children=[
                        html.Div(className="label", children="Legend"),
                        html.Ul(className="legend-list", children=[
                            _legend_item(THEME["focus"], "Focus region"),
                            _legend_item(THEME["expanded"], "Expanded region"),
                            _legend_item(THEME["active"], "Active region"),
                            _legend_item(THEME["inactive"], "Inactive region"),
                            html.Li([html.Span(style={"color": THEME["mutual"], "fontWeight": 700}, children="— "), "Mutual embassy"]),
                            html.Li([html.Span(style={"color": THEME["oneway"], "fontWeight": 700}, children="— "), "One-way embassy"]),
                            html.Li([html.Span(style={"color": THEME["historical"], "fontWeight": 700}, children="- - "), "Historical (restored)"]),
                            html.Li([html.Span(style={"color": THEME["historical_removed"], "fontWeight": 700}, children="·· "), "Historical (currently removed)"]),
                        ]),
                    ]),
                    html.Pre(id="details-box", className="pre-panel", children="Select a region to see details."),
                ]),
            ]),
            html.Div(className="card", children=[
                html.Div(className="card-header", children="Refresh Status"),
                html.Div(className="card-body", children=[
                    html.Div(className="refresh-top", children=[
                        html.Span("Worker state", className="label"),
                        html.Div(id="refresh-status-pill", children=_refresh_status_pill(_initial_refresh_status)),
                    ]),
                    html.Pre(id="refresh-status-box", className="pre-panel pre-panel-compact", children=_format_refresh_status(_initial_refresh_status)),
                ]),
            ]),
        ]),
    ]),
    html.Div(className="card", children=[
        html.Div(className="card-header", children="Graph Summary"),
        html.Div(className="card-body", children=[html.Pre(id="summary-box", className="pre-panel pre-panel-compact")]),
    ]),
])


def _resolve_selected_generation(value: Any, generation_ids: list[int]) -> int | None:
    if not generation_ids:
        return None
    if value is None:
        return generation_ids[-1]
    try:
        gid = int(value)
    except Exception:
        return generation_ids[-1]
    return gid if gid in generation_ids else generation_ids[-1]


@app.callback(
    Output("generation-select", "options"), Output("generation-select", "value"),
    Input("reload-btn", "n_clicks"), Input("refresh-status-interval", "n_intervals"), State("generation-select", "value"),
)
def refresh_generation_options(_reload_clicks, _n, current_value):
    # New generations are detected via the directory signature; an explicit
    # reload forces a re-scan inside the explorer callback.
    ids = _generation_ids()
    if not ids:
        return [], None
    options = [{"label": f"gen-{gid:06d}" + (" (latest)" if gid == ids[-1] else ""), "value": gid} for gid in ids]
    return options, _resolve_selected_generation(current_value, ids)


@app.callback(
    Output("region-search", "options"),
    Input("region-search", "search_value"), Input("reload-btn", "n_clicks"), Input("selected-generation-id", "data"), State("region-search", "value"),
)
def update_search_options(search_value, _reload_clicks, selected_generation_id, current_value):
    try:
        snapshot = get_snapshot(generation_id=selected_generation_id, force=False)
    except Exception:
        logger.exception("Region search could not load generation %r", selected_generation_id)
        return []
    query = (search_value or "").strip()
    # Avoid showing arbitrary alphabetical defaults (dataset starts with numeric names like "00000..."),
    # which looks like broken/random results. Show matches only when the user types.
    names = snapshot.search_regions(query, limit=20) if query else []
    if current_value:
        canon = snapshot.resolve_name(current_value)
        if canon and canon not in names:
            names = [canon] + names
    return [{"label": n, "value": n} for n in names]


@app.callback(
    Output("explorer-state", "data"), Output("load-status", "children"), Output("loaded-generation-id", "data"), Output("selected-generation-id", "data"),
    Input("select-btn", "n_clicks"), Input("back-btn", "n_clicks"), Input("reset-btn", "n_clicks"), Input("reload-btn", "n_clicks"), Input("generation-select", "value"), Input("network-graph", "clickData"),
    State("region-search", "value"), State("explorer-state", "data"), State("selected-generation-id", "data"),
    prevent_initial_call=False,
)
def update_explorer(_select, _back, _reset, _reload, generation_value, click_data, selected_region, state_data, current_selected_gen):
    ctx = callback_context
    trigger = ctx.triggered[0]["prop_id"].split(".")[0] if ctx.triggered else None
    ids = _generation_ids()
    selected_generation_id = _resolve_selected_generation(generation_value if trigger == "generation-select" else current_selected_gen, ids)
    force_reload = trigger == "reload-btn"
    if force_reload:
        clear_snapshot_cache()
        clear_generation_ids_cache()
        ids = _generation_ids(force=True)
        selected_generation_id = _resolve_selected_generation(generation_value, ids)
    try:
        snapshot = get_snapshot(generation_id=selected_generation_id, force=False)
    except NoCommittedGenerationError as e:
        return (state_data or {"focus": None, "expanded": [], "history": []}, f"No committed generation found: {e}", None, None)
    except Exception as e:
        return (state_data or {"focus": None, "expanded": [], "history": []}, f"Error loading generation: {e}", selected_generation_id, selected_generation_id)

    state = normalize_state(state_data, snapshot)
    if trigger == "select-btn" and selected_region:
        state = select_region(state, selected_region, snapshot)
    elif trigger == "back-btn":
        state = back(state, snapshot)
    elif trigger == "reset-btn":
        state = reset(state)
    elif trigger == "network-graph" and click_data:
        points = click_data.get("points") or []
        if points:
            clicked = points[0].get("customdata") or points[0].get("text")
            if isinstance(clicked, str) and clicked:
                clicked = clicked.replace(" [inactive]", "")
                state = select_region(state, clicked, snapshot)
    else:
        state = normalize_state(state_data, snapshot)

    status = f"Loaded generation {snapshot.generation_id} ({len(snapshot.region_names)} regions). Read-only snapshot; no live refresh on load."
    return ({"focus": state.focus, "expanded": state.expanded, "history": state.history}, status, snapshot.generation_id, snapshot.generation_id)


@app.callback(
    Output("refresh-status-box", "children"), Output("refresh-status-pill", "children"),
    Input("refresh-status-interval", "n_intervals"), Input("start-queue-refresh-btn", "n_clicks"), Input("start-full-refresh-btn", "n_clicks"),
    State("refresh-limit", "value"), prevent_initial_call=False,
)
def update_refresh_status(_n, _queue_clicks, _full_clicks, limit_value):
    ctx = callback_context
    trigger = ctx.triggered[0]["prop_id"].split(".")[0] if ctx.triggered else None
    limit = None
    if limit_value not in (None, ""):
        try:
            limit = int(limit_value)
            if limit <= 0:
                limit = None
        except Exception:
            limit = None

    if trigger == "start-queue-refresh-btn":
        result = _worker.start(mode="queue", limit=limit)
        status = result.get("status") or read_refresh_status(STATE_DIR)
        if not result.get("started"):
            status = dict(status)
            status["message"] = f"Refresh not started ({result.get('reason')}). " + (status.get("message") or "")
        return _format_refresh_status(status), _refresh_status_pill(status)
    if trigger == "start-full-refresh-btn":
        result = _worker.start(mode="full", limit=limit)
        status = result.get("status") or read_refresh_status(STATE_DIR)
        if not result.get("started"):
            status = dict(status)
            status["message"] = f"Refresh not started ({result.get('reason')}). " + (status.get("message") or "")
        return _format_refresh_status(status), _refresh_status_pill(status)

    status = read_refresh_status(STATE_DIR)
    return _format_refresh_status(status), _refresh_status_pill(status)


@app.callback(
    Output("network-graph", "figure"), Output("summary-box", "children"), Output("details-box", "children"),
    Input("explorer-state", "data"), Input("edge-filters", "value"), Input("loaded-generation-id", "data"),
)
def render_graph(state_data, edge_filters, loaded_generation_id):
    try:
        snapshot = get_snapshot(generation_id=loaded_generation_id, force=False)
    except Exception as e:
        return _empty_figure("Embassy Network Explorer", str(e)), str(e), str(e)

    filters = set(edge_filters or [])
    graph = build_graph(
        snapshot,
        state_data,
        show_mutual="mutual" in filters,
        show_oneway="oneway" in filters,
        show_historical="historical" in filters,
        include_inactive="inactive" in filters,
    )
    focus = graph.get("focus")
    return _graph_to_figure(graph), _summary_text(graph, snapshot), _details_text(snapshot, focus)


if __name__ == "__main__":
    # Local dev entrypoint; no live NationStates refresh.
    app.run(debug=False)
