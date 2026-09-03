"""Generate the three Pigeon dashboards (Grafana dashboard schema v2).

Run:  python grafana/build_dashboards.py
Emits: grafana/pigeon-overview.json, pigeon-supply.json, pigeon-engine.json

WHY A GENERATOR and not three hand-edited JSON files: the three dashboards share a datasource
contract, a variable set, a colour/threshold vocabulary and about forty near-identical panel
skeletons. Hand-maintaining that in ~150KB of JSON is how the previous dashboard drifted from
the metrics it queried. Change a convention here and all three follow.

READING THE PANELS -- the conventions the old dashboard got bitten by:

* RATES ARE PER HOUR, NEVER PER SECOND. A source run happens a few times an hour; rate() over
  5m yields 0.003/s and every y-axis gridline renders as "0.0". Everything user-facing is
  `rate(...) * 3600` with an explicit "/hour" axis label.
* ONE MAGNITUDE PER AXIS. Plotting 450,000 total jobs next to 6,000 India jobs pins the second
  series to zero. Ratios get their own percent panel; absolutes get their own.
* NO clamp_min ON A RATE RATIO. clamp_min(x, 1) is a divide-by-zero guard for COUNTS. Applied
  to a per-second rate (typically 0.7/s) it replaces the real denominator with 1 and silently
  understates the ratio. Ratios here divide counts over a window instead.
* "No data" MUST NOT MEAN ZERO. A counter that has never been incremented has no series at
  all, so a healthy zero and a broken panel look identical. Stat panels that should read 0
  use `or vector(0)`.
* PANELS MARKED [after deploy] read the metrics added on this branch. They are correct but
  empty until the feed ships; that is deliberate, not a broken panel.
"""
import json
import os

VIZ_VERSION = "13.2.0-30537469096"
OUT_DIR = os.path.dirname(os.path.abspath(__file__))

# ATS platform codes as they appear on the REGISTRY gauges (the board registry speaks short
# codes; the ingest metrics and the LISTING registry speak domains). Surfaced in panel
# descriptions so one dashboard doesn't read "gh" while its neighbour reads "greenhouse.io"
# with nothing connecting them.
ATS_CODE_KEY = ("gh=greenhouse · lv=lever · as=ashby · sr=smartrecruiters · wk=workable · "
                "bz=breezy · ke=keka · zr=zoho · gt=greythr · zp=zappyhire · "
                "ic=icims · tk=trakstar · sf=successfactors · hb=hirebridge · tl=taleo")

# The vocabulary note that has to appear wherever boards and listing targets share a panel.
POLLING_UNIT_NOTE = (
    "A POLLING UNIT is whatever that source schedules: for ats/workday it is a company careers "
    "BOARD, for niche/jobspy it is a listing page or search QUERY. Different nouns, identical "
    "polling contract (poll tier, next-poll time, last status, failure streak), so they share "
    "these panels and split on `kind`.")

GREEN, RED, AMBER, BLUE, PURPLE = "green", "red", "orange", "blue", "purple"


# --------------------------------------------------------------------------- primitives
def q(expr, legend=None, ref="A", ds="prom", instant=False, fmt=None, hide=False):
    spec = {"editorMode": "code", "expr": expr}
    if ds == "prom":
        spec["range"] = not instant
        if instant:
            spec["instant"] = True
            spec["range"] = False
    else:
        spec["queryType"] = "range"
    if legend is not None:
        spec["legendFormat"] = legend
    if fmt:
        spec["format"] = fmt
    return {"kind": "PanelQuery", "spec": {
        "query": {"kind": "DataQuery", "group": "prometheus" if ds == "prom" else "loki",
                  "version": "v0", "datasource": {"name": "${prom}" if ds == "prom" else "${loki}"},
                  "spec": spec},
        "refId": ref, "hidden": hide}}


def thresholds(*steps):
    """steps: (value_or_None, colour) pairs. First must be None (the base)."""
    return {"mode": "absolute",
            "steps": [{"value": v, "color": c} for v, c in steps]}


def panel(pid, title, viz, queries, *, desc="", unit="short", decimals=None, mn=None, mx=None,
          thr=None, mappings=None, overrides=None, options=None, custom=None, transforms=None,
          no_value=None):
    defaults = {"unit": unit, "color": {"mode": "palette-classic"},
                "thresholds": thr or thresholds((None, GREEN))}
    if decimals is not None:
        defaults["decimals"] = decimals
    if mn is not None:
        defaults["min"] = mn
    if mx is not None:
        defaults["max"] = mx
    if mappings:
        defaults["mappings"] = mappings
    if no_value is not None:
        defaults["noValue"] = no_value
    if custom:
        defaults["custom"] = custom
    return {"kind": "Panel", "spec": {
        "id": pid, "title": title, "description": desc, "links": [],
        "data": {"kind": "QueryGroup", "spec": {
            "queries": queries, "transformations": transforms or [], "queryOptions": {}}},
        "vizConfig": {"kind": "VizConfig", "group": viz, "version": VIZ_VERSION, "spec": {
            "options": options or {},
            "fieldConfig": {"defaults": defaults, "overrides": overrides or []}}}}}


TS_CUSTOM = {
    "axisBorderShow": False, "axisCenteredZero": False, "axisColorMode": "text",
    "axisLabel": "", "axisPlacement": "auto", "barAlignment": 0, "barWidthFactor": 0.6,
    "drawStyle": "line", "fillOpacity": 12, "gradientMode": "none",
    "hideFrom": {"legend": False, "tooltip": False, "viz": False}, "insertNulls": False,
    "lineInterpolation": "linear", "lineWidth": 2, "pointSize": 5,
    "scaleDistribution": {"type": "linear"}, "showPoints": "never", "showValues": False,
    "spanNulls": True, "stacking": {"group": "A", "mode": "none"},
    "thresholdsStyle": {"mode": "off"},
}


def ts_custom(**kw):
    c = dict(TS_CUSTOM)
    stack = kw.pop("stack", None)
    if stack:
        c["stacking"] = {"group": "A", "mode": stack}
    bars = kw.pop("bars", False)
    if bars:
        c.update(drawStyle="bars", fillOpacity=70, lineWidth=1)
    c.update(kw)
    return c


def legend(placement="bottom", calcs=(), show=True, mode="list"):
    return {"calcs": list(calcs), "displayMode": mode, "placement": placement,
            "showLegend": show}


def ts_options(calcs=("mean", "max"), placement="bottom", show=True, mode="table"):
    return {"legend": legend(placement, calcs, show, mode),
            "tooltip": {"hideZeros": False, "mode": "multi", "sort": "desc"}}


def timeseries(pid, title, queries, *, axis_label="", **kw):
    custom = kw.pop("custom", None) or ts_custom()
    if axis_label:
        custom = dict(custom, axisLabel=axis_label)
    kw.setdefault("options", ts_options())
    return panel(pid, title, "timeseries", queries, custom=custom, **kw)


def stat(pid, title, queries, *, graph="none", text_size=None, **kw):
    opts = {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "orientation": "auto", "textMode": "auto", "colorMode": "value",
            "graphMode": graph, "justifyMode": "auto", "wideLayout": True,
            "showPercentChange": False, "percentChangeColorMode": "standard"}
    if text_size:
        opts["text"] = {"valueSize": text_size}
    kw.setdefault("options", opts)
    return panel(pid, title, "stat", queries, **kw)


def bargauge(pid, title, queries, *, display="gradient", horizontal=True, **kw):
    kw.setdefault("options", {
        "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
        "orientation": "horizontal" if horizontal else "vertical",
        "displayMode": display, "valueMode": "color", "showUnfilled": True,
        "minVizWidth": 8, "minVizHeight": 16, "maxVizHeight": 300,
        "namePlacement": "auto", "sizing": "auto",
        "legend": legend(show=False)})
    return panel(pid, title, "bargauge", queries, **kw)


def table(pid, title, queries, **kw):
    kw.setdefault("options", {
        "showHeader": True, "cellHeight": "sm",
        "footer": {"show": False, "reducer": ["sum"], "countRows": False, "fields": ""}})
    return panel(pid, title, "table", queries, **kw)


def logs(pid, title, queries, **kw):
    kw.setdefault("options", {
        "showTime": True, "showLabels": False, "showCommonLabels": False,
        "wrapLogMessage": True, "prettifyLogMessage": True, "enableLogDetails": True,
        "dedupStrategy": "none", "sortOrder": "Descending"})
    return panel(pid, title, "logs", queries, **kw)


# --------------------------------------------------------------------------- layout
def row(title, items, *, collapse=False):
    grid, x, y = [], 0, 0
    for el, w, h in items:
        if x + w > 24:
            x, y = 0, y + h
        grid.append({"kind": "GridLayoutItem", "spec": {
            "x": x, "y": y, "width": w, "height": h,
            "element": {"kind": "ElementReference", "name": el}}})
        x += w
    return {"kind": "RowsLayoutRow", "spec": {
        "title": title, "collapse": collapse,
        "layout": {"kind": "GridLayout", "spec": {"items": grid}}}}


def ds_var(name, plugin, label):
    return {"kind": "DatasourceVariable", "spec": {
        "name": name, "pluginId": plugin, "refresh": "onDashboardLoad", "regex": "",
        "current": {"text": "", "value": ""}, "options": [], "multi": False,
        "includeAll": False, "label": label, "hide": "hideVariable",
        "skipUrlSync": False, "allowCustomValue": True}}


def query_var(name, label, query, ds="prom", all_value=".*", multi=True):
    return {"kind": "QueryVariable", "spec": {
        "name": name, "current": {"text": ["All"], "value": ["$__all"]}, "label": label,
        "hide": "dontHide", "refresh": "onDashboardLoad", "skipUrlSync": False,
        "query": {"kind": "DataQuery", "group": "prometheus" if ds == "prom" else "loki",
                  "version": "v0",
                  "datasource": {"name": "${prom}" if ds == "prom" else "${loki}"},
                  "spec": {"query": query, "refId": "StandardVariableQuery"}},
        "regex": "", "regexApplyTo": "value", "sort": "alphabeticalAsc", "definition": query,
        "options": [], "multi": multi, "includeAll": True, "allValue": all_value,
        "allowCustomValue": True}}


def text_var(name, label, desc):
    return {"kind": "TextVariable", "spec": {
        "name": name, "current": {"text": "", "value": ""}, "query": "", "label": label,
        "hide": "dontHide", "skipUrlSync": False, "description": desc}}


def dashboard(title, desc, tags, elements, rows, variables, *, refresh="1m", frm="now-24h"):
    return {
        "annotations": [{"kind": "AnnotationQuery", "spec": {
            "query": {"kind": "DataQuery", "group": "grafana", "version": "v0",
                      "datasource": {"name": "-- Grafana --"}, "spec": {}},
            "enable": True, "hide": True, "iconColor": "rgba(0, 211, 255, 1)",
            "name": "Annotations & Alerts", "builtIn": True}}],
        "cursorSync": "Crosshair", "description": desc, "editable": True,
        "elements": elements, "layout": {"kind": "RowsLayout", "spec": {"rows": rows}},
        "links": [], "liveNow": False, "preload": False, "tags": tags,
        "timeSettings": {"timezone": "browser", "from": frm, "to": "now",
                         "autoRefresh": refresh,
                         "autoRefreshIntervals": ["10s", "30s", "1m", "5m", "15m", "1h"],
                         "hideTimepicker": False, "fiscalYearStartMonth": 0},
        "title": title, "variables": variables}


def collect(*panels):
    """Panel list -> the `elements` map, keyed panel-<id>."""
    return {f"panel-{p['spec']['id']}": p for p in panels}


def write(name, doc):
    path = os.path.join(OUT_DIR, name)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")
    n = len(doc["elements"])
    print(f"  wrote {name:26} {n:>2} panels  {os.path.getsize(path)/1024:6.1f} KB")


# --------------------------------------------------------------------------- shared bits
UP_MAP = [{"type": "value", "options": {"0": {"text": "DOWN", "color": RED, "index": 0},
                                        "1": {"text": "UP", "color": GREEN, "index": 1}}}]

BASE_VARS = [ds_var("prom", "prometheus", "Prometheus"), ds_var("loki", "loki", "Loki")]
SOURCE_VAR = query_var("source", "Source", "label_values(feed_source_runs_total, source)")
PLATFORM_VAR = query_var("platform", "Platform",
                         "label_values(feed_jobs_fetched_total, platform)")


def hours_since_success(src_filter=True):
    f = '{source=~"$source"}' if src_filter else ""
    return f"(time() - feed_source_last_success_timestamp_seconds{f}) / 3600"
