"""
The MCP tools: what an assistant can read from the catalog and change in it.

Every tool that works on frames takes the same `filters` object, so a selection tried out
with search_frames can be passed on unchanged to grade_frames, export_frames and the
rest. Selection, rollups and changes go through the functions behind the web UI and
/api/v1, so all of them agree.

Results are kept small — unknown values left out, lists cut to a size a model can read,
with the offset to continue from — because everything returned takes up the assistant's
context.
"""
import base64
import contextlib
import csv
import difflib
import functools
import inspect
import io
import json
import logging
import math
import os
import re
import threading
import secrets
import time
from collections import OrderedDict, defaultdict
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Dict, List, Literal, Optional

import numpy as np
from fastapi import HTTPException
from mcp.server.mcpserver.exceptions import ResourceNotFoundError, ToolError
from mcp.server.mcpserver.tools.base import Tool
from mcp_types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field
from sqlalchemy import distinct, func, or_

import config
import expression as expr_engine
import jobqueue
import mcp_auth
import public_api as api
import public_schemas as S
import scanner
from database import FitsFile, SavedQuery, SessionLocal, Target, WatchedPath, get_config

log = logging.getLogger("fitsql.mcp.tools")

MAX_CHARS = 40_000                       # of JSON in one result; clients cut or refuse longer ones
IMAGE_PX = 1568                          # models scale larger images down to about this


def _core():
    import main                          # imported late: main imports this module
    return main


# ── Who is calling ────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Caller:
    credential: mcp_auth.Credential
    links: str                           # base address of the web UI
    address: str                         # base address the caller reaches this server at


caller: ContextVar[Optional[Caller]] = ContextVar("fitsql_mcp_caller", default=None)
WRITE_TOOLS = set()


def can_write() -> bool:
    c = caller.get()
    return bool(c and c.credential.can_write)


# ── Registration ──────────────────────────────────────────────────────────────
_registry = []

# How many tools may work through the catalog at once. SQLite returns to Python for every
# row, and threads that do so at the same time mostly wait for each other: on 50,000 frames,
# 8 scans took 4 s two at a time and 32 s all at once.
_turns = threading.BoundedSemaphore(2)


def tool(title: str, out=None, *, write=False, destructive=False, idempotent=None, reads_files=False):
    """Register a function as a tool. It returns plain data, checked against the model `out`,
    or a finished CallToolResult (`out=None`: text only). `reads_files`: may wait for a slow
    disk or share, so it doesn't take one of the _turns."""
    def decorate(fn):
        @functools.wraps(fn)
        def run(*args, **kwargs):
            if write:
                log.info("%s by %s: %s", fn.__name__, caller.get().credential.name if caller.get() else "?",
                         {k: v.model_dump(exclude_none=True) if isinstance(v, BaseModel) else v
                          for k, v in kwargs.items() if v is not None})
            try:
                with contextlib.nullcontext() if reads_files else _turns:
                    result = fn(*args, **kwargs)
            except api.ApiException as e:
                raise ToolError(_api_error(e))
            except HTTPException as e:
                raise ToolError(str(e.detail))
            except OverflowError:
                raise ToolError("A number in the arguments is too large.")
            except jobqueue.QueueUnavailable:
                raise ToolError("The job queue (Redis) is unavailable, so nothing was started.")
            return result if isinstance(result, CallToolResult) else reply(result)

        returns = Annotated[CallToolResult, out] if out else CallToolResult
        run.__signature__ = inspect.signature(fn).replace(return_annotation=returns)
        t = Tool.from_function(
            run, title=title, description=inspect.cleandoc(fn.__doc__), structured_output=bool(out) or False,
            annotations=ToolAnnotations(title=title, read_only_hint=not write, destructive_hint=destructive,
                                        idempotent_hint=not write if idempotent is None else idempotent,
                                        open_world_hint=False),
            meta={"securitySchemes": [{"type": "oauth2", "scopes": [mcp_auth.WRITE if write else mcp_auth.READ]}]})
        # Unknown arguments are an error: a misspelt filter silently ignored would select everything
        model = t.fn_metadata.arg_model
        model.model_config["extra"] = "forbid"
        model.model_rebuild(force=True)
        t.parameters = _plain_schema(t.parameters)
        t.parameters["additionalProperties"] = False
        if write:
            WRITE_TOOLS.add(t.name)
        _registry.append(t)
        return fn
    return decorate


def _plain_schema(schema: dict) -> dict:
    """The same JSON schema without $ref and `null` alternatives, which several clients and
    models handle badly. (null is still accepted.)"""
    defs = schema.get("$defs", {})

    def walk(node):
        if isinstance(node, list):
            return [walk(v) for v in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            node = {**defs[node["$ref"].rsplit("/", 1)[1]], **{k: v for k, v in node.items() if k != "$ref"}}
        options = node.get("anyOf")
        if options and {"type": "null"} in options:
            rest = [o for o in options if o != {"type": "null"}]
            node = {k: v for k, v in node.items() if k not in ("anyOf", "default")}
            node = {**(walk(rest[0]) if len(rest) == 1 else {"anyOf": rest}), **node}
        if node.get("default", 0) is None:
            node = {k: v for k, v in node.items() if k != "default"}
        return {k: {n: walk(p) for n, p in v.items()} if k == "properties" else walk(v)
                for k, v in node.items() if k != "$defs"}

    return walk(schema)


def _api_error(e: api.ApiException) -> str:
    details = e.details or {}
    if e.code == "invalid_field":
        return f"Unknown field(s): {', '.join(details.get('unknown', []))}. get_reference(topic='fields') lists them."
    if e.code == "invalid_sort":
        return f"Can't sort by {', '.join(details.get('unknown', []))}. get_reference(topic='fields') marks sortable fields."
    if e.code == "invalid_expression":
        hint = " Use filters.grade, or the flags rejected and accepted." if "variable: grade" in e.message else ""
        return f"{e.message}.{hint} get_reference(topic='expressions') explains the syntax."
    return e.message


# ── Results ───────────────────────────────────────────────────────────────────
def clean(v):
    """`v` as compact JSON data: rounded, no NaN, `integration_sec` as hours, unknowns left out."""
    if isinstance(v, BaseModel):
        v = v.model_dump(exclude_unset=True)
    if isinstance(v, dict):
        out = {}
        for k, x in v.items():
            if k.endswith("integration_sec"):
                k, x = k[:-3] + "hours", round(float(x or 0) / 3600, 2)
            x = clean(x)
            if x is not None:
                out[k] = x
        return out
    if isinstance(v, (list, tuple, set)):
        return [clean(x) for x in v]
    if isinstance(v, np.generic):
        v = v.item()
    if isinstance(v, float):
        if not math.isfinite(v):
            return None
        v = round(v, 4)
        return int(v) if v.is_integer() else v
    if isinstance(v, datetime):
        return api._iso_utc(v)
    return v


def _dumps(data) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def reply(data, *blocks) -> CallToolResult:
    data = clean(data)
    return CallToolResult(content=[TextContent(type="text", text=_dumps(data)), *blocks], structured_content=data)


def text_reply(*texts) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=t) for t in texts])


class Out(BaseModel):
    model_config = ConfigDict(extra="allow")


class Page(Out):
    total: int = Field(..., description="Everything that matches, not just what is returned.")
    returned: int
    next_offset: Optional[int] = Field(None, description="Pass as `offset` to continue; absent at the end.")


def page(name: str, items, total: int, offset: int, **more) -> dict:
    """One page of a list, shortened if it would be too long to return."""
    kept, size = [], 0
    for item in items:
        item = clean(item)
        size += len(_dumps(item)) + 1
        if kept and size > MAX_CHARS:
            break
        kept.append(item)
    end = offset + len(kept)
    return {"total": total, "returned": len(kept), "next_offset": end if kept and end < total else None,
            **more, name: kept}


def _slice(name: str, items: list, limit: int, offset: int, **more) -> dict:
    return page(name, items[offset:offset + limit], len(items), offset, **more)


# ── Selecting frames ──────────────────────────────────────────────────────────
def _to_list(v):
    if isinstance(v, str):
        text = v.strip()
        if text.startswith("["):
            try:
                return json.loads(text)
            except ValueError:
                pass
        return [x.strip() for x in text.split(",") if x.strip()]
    return [v] if isinstance(v, (int, float)) and not isinstance(v, bool) else v


# Models often send one value, or a comma-separated string, where a list is meant
Names = Annotated[List[str], BeforeValidator(_to_list)]
Ids = Annotated[List[int], BeforeValidator(_to_list)]



def _check_date(v: str) -> str:
    """Dates are compared as text with DATE-OBS, so anything but ISO format would select nonsense."""
    v = v.strip().upper().replace(" ", "T").removesuffix("Z")
    if not v:
        return v
    try:
        if not re.fullmatch(r"\d{4}(-\d\d(-\d\d(T\d\d(:\d\d(:\d\d(\.\d{1,6})?)?)?)?)?)?", v):
            raise ValueError
        datetime.fromisoformat(v + "0000-01-01"[len(v):] if len(v) < 10 else v)
    except ValueError:
        raise ValueError("use YYYY-MM-DD or YYYY-MM-DDTHH:MM (UTC)")
    return v


Date = Annotated[str, AfterValidator(_check_date)]
Expression = Annotated[str, Field(max_length=4000)]

IMAGE_TYPES = {"light": "Light Frame", "dark": "Dark Frame", "flat": "Flat Frame", "bias": "Bias Frame"}


class FrameFilter(BaseModel):
    """Which frames. All given conditions must hold."""
    model_config = ConfigDict(extra="forbid")

    frame_ids: Optional[Ids] = Field(None, min_length=1, max_length=5000, description="Only these frames.")
    object: Optional[Names] = Field(None, min_length=1, description="Target names from the OBJECT header. Case and spaces are "
                                                      "ignored, * is a wildcard: [\"M31\", \"NGC7023*\"].")
    image_type: Optional[Literal["light", "dark", "flat", "bias", "any"]] = Field(
        None, description="Default: light (any when frame_ids is given).")
    filter: Optional[Names] = Field(None, min_length=1, description="Optical filters, e.g. [\"Ha\", \"OIII\"].")
    camera: Optional[Names] = Field(None, min_length=1, description="Camera names; part of the name is enough.")
    telescope: Optional[Names] = Field(None, min_length=1, description="Telescope names; part of the name is enough.")
    date_from: Optional[Date] = Field(None, description="UTC date or date-time, inclusive: 2026-05-13 or "
                                                       "2026-05-13T22:00.")
    date_to: Optional[Date] = Field(None, description="Inclusive; a plain date means that whole day.")
    grade: Optional[Literal["accepted", "rejected", "unmarked", "not_rejected"]] = Field(
        None, description="The user's own verdict on the frame.")
    path: Optional[str] = Field(None, description="Text in the file path; % is a wildcard.")
    solved: Optional[bool] = Field(None, description="Has a plate solution.")
    target_id: Optional[int] = Field(None, description="Frames that cover a custom target (see list_targets).")
    ra_deg: Optional[float] = Field(None, ge=0, le=360, description="With dec_deg: frames that cover this sky "
                                                                    "position (J2000 degrees).")
    dec_deg: Optional[float] = Field(None, ge=-90, le=90)
    radius_deg: Optional[float] = Field(None, gt=0, le=180, description="With ra_deg and dec_deg: frames centred "
                                                                        "within this distance instead.")
    indexed_since: Optional[datetime] = Field(None, description="Added to the catalog since this UTC time.")
    failed: Optional[bool] = Field(None, description="true: files that could not be read instead (status.index_error "
                                                     "says why).")
    where: Optional[Expression] = Field(None, description="Expression for everything else, e.g. `hfr < median(hfr) + "
                                 "2*mad(hfr) && altitude > 30 && !satellite`. See get_reference.")
    saved_query_id: Optional[int] = Field(None, description="The selection of a saved query (rejected frames left out, "
                                                            "as in the app). Can't be combined with other filters.")


Filters = Annotated[Optional[FrameFilter], Field(description="Which frames; omit for all light frames.")]
Limit = Annotated[int, Field(ge=1, le=200)]
Offset = Annotated[int, Field(ge=0, description="Skip this many; see next_offset.")]


@contextlib.contextmanager
def session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _key(name: str) -> str:
    return re.sub(r"\s+", "", name).casefold()


def _names(db, column, what: str, patterns, partial: bool) -> list:
    """The catalog's own spellings of the names asked for. An unknown name is an error that
    lists what there is, which gets a model further than an empty result."""
    known = [v for v, in db.query(distinct(column)).filter(column.isnot(None)).all()]
    found = []
    for pattern in patterns:
        key = _key(pattern)
        hits = [v for v in known if _key(v) == key]          # also names that contain a *, like V* RR Lyr
        if not hits and "*" in key:
            rx = expr_engine.wildcard_regex([re.escape(part) for part in key.split("*")])
            hits = [v for v in known if rx.fullmatch(_key(v))]
        if not hits and partial:
            hits = [v for v in known if key in _key(v)]
        if not hits:
            similar = [v for v in known if key and (key in _key(v) or _key(v) in key)]
            close = difflib.get_close_matches(key, {_key(v): v for v in known}, n=8, cutoff=0.6)
            similar += [v for v in known if _key(v) in close and v not in similar]
            options = sorted(known) if len(known) <= 15 else similar[:15]
            raise ToolError(f"No {what} is called “{pattern}”. " + (
                f"{'Known' if len(known) <= 15 else 'Similar'}: {', '.join(options)}." if options else
                f"{len(known)} others exist; get_overview and list_targets show them."))
        found += hits
    return list(dict.fromkeys(found))


class Selection:
    """The frames a FrameFilter picks."""

    def __init__(self, db, filters: Optional[FrameFilter]):
        self.db, self.filters = db, filters or FrameFilter()
        self.saved, self.unmeasured = None, {}
        f = self.filters
        if f.saved_query_id is not None:
            if f.model_dump(exclude_none=True, exclude={"saved_query_id"}):
                raise ToolError("saved_query_id can't be combined with other filters. To refine a saved query, copy "
                                "its expression (list_saved_queries) into `where`.")
            self.saved = api._saved_or_404(db, f.saved_query_id)["query"]
            return
        if (f.ra_deg is None) != (f.dec_deg is None) or (f.radius_deg is not None and f.ra_deg is None):
            raise ToolError("Give ra_deg and dec_deg together (radius_deg is optional).")
        kind = f.image_type or ("any" if f.frame_ids is not None or f.failed else "light")
        sky = None
        if f.target_id is not None:
            t = db.get(Target, f.target_id)
            if t is None:
                raise ToolError(f"There is no custom target {f.target_id}. list_targets(kind='custom') shows them.")
            sky = _core().sky_expression(t.ra, t.dec, t.radius_deg)
        spot = f.ra_deg is not None
        self.query = api.FrameFilters(
            ids=f.frame_ids, image_type=None if kind == "any" else [IMAGE_TYPES[kind]],
            object=f.object and _names(db, FitsFile.object, "target", f.object, partial=False),
            filter=f.filter and _names(db, FitsFile.filter, "filter",
                                       [scanner._normalize_filter(v) or v for v in f.filter], partial=False),
            camera=f.camera and _names(db, FitsFile.instrume, "camera", f.camera, partial=True),
            telescope=f.telescope and _names(db, FitsFile.telescop, "telescope", f.telescope, partial=True),
            date_from=f.date_from, date_to=f.date_to, path_like=f.path, solved=f.solved,
            grade={"not_rejected": "accepted,unmarked"}.get(f.grade, f.grade), indexed_since=f.indexed_since,
            covers_ra=f.ra_deg if spot and f.radius_deg is None else None,
            covers_dec=f.dec_deg if spot and f.radius_deg is None else None,
            near_ra=f.ra_deg if f.radius_deg else None, near_dec=f.dec_deg if f.radius_deg else None,
            radius_deg=f.radius_deg, sky=sky, where=f.where, indexing="failed" if f.failed else "ok")

    def rows(self, order=(), columns=()) -> list:
        """All of them, as light rows (see main.EVAL_COLUMNS)."""
        if self.saved is not None:
            return api.saved_query_rows(self.db, self.saved, order, columns=columns, unmeasured=self.unmeasured)
        return api.matching_rows(self.db, self.query, order, columns, self.unmeasured)

    def page(self, order, offset: int, limit: int, with_header=False):
        """(how many there are, the full frames of one page)."""
        if self.saved is not None:
            return api.saved_query_page(self.db, self.saved, order, offset, limit, with_header=with_header,
                                        unmeasured=self.unmeasured)
        return api.select_frames(self.db, self.query, order, offset, limit, with_header, self.unmeasured)

    def note(self) -> Optional[str]:
        """Says so when an expression rests on metrics that many frames lack: "0 frames with
        satellite trails" means something else when nobody looked."""
        gaps = [f"{name} isn't measured for {n} of the {total} frames considered"
                for name, (n, total) in self.unmeasured.items() if n * 10 >= total]
        return f"{'; '.join(gaps)}. Comparisons and flags based on it are false for those." if gaps else None

    def only_ids(self) -> bool:
        return set(self.filters.model_dump(exclude_none=True)) == {"frame_ids"} and bool(self.filters.frame_ids)

    def confirm(self, rows: list, expected: Optional[int], action: str):
        """Changes to a selection need the count the assistant believes it holds: that catches
        filters that match more than intended, and frames that changed since."""
        if self.only_ids() or expected == len(rows):
            return
        was = "" if expected is None else f", not {expected}"
        raise ToolError(f"Nothing was changed. These filters match {len(rows)} frames{was}. If that is what the user "
                        f"wants to {action}, call again with expected_count={len(rows)}."
                        + (f" Note: {note}" if (note := self.note()) else ""))


# ── Fields ────────────────────────────────────────────────────────────────────
@functools.lru_cache(maxsize=1)
def _field_aliases() -> dict:
    """Short name -> field path: expression variables (`hfr`) and unambiguous last parts (`hfr_px`)."""
    leaves = defaultdict(list)
    for group, model in {**S.FRAME_GROUPS, "sequence": S.SequenceInfo}.items():
        for leaf in model.model_fields:
            leaves[leaf].append(f"{group}.{leaf}")
    out = {leaf: paths[0] for leaf, paths in leaves.items() if len(paths) == 1}
    by_column = {col.key: path for path, col in api.SORTABLE.items()}
    for var, col in _core().QUERY_VARS.items():
        if col.key in by_column:
            out[var] = by_column[col.key]
    return out | {"date": "capture.date_obs", "grade": "status.grade", "exposure": "capture.exposure_s"}


def _path(name: str, groups=False) -> str:
    """The field path behind a short name. `quality` is both a group and a metric: `groups` decides."""
    name = name.strip()
    if name == "id" or "." in name or (groups and (name in S.FRAME_GROUPS or name in S.HEAVY_GROUPS)):
        return name
    return _field_aliases().get(name, name)


def _order(sort) -> list:
    return api.parse_sort(",".join(("-" if s.startswith("-") else "") + _path(s.lstrip("-+")) for s in sort or [])
                          or None)


FRAME_FIELDS = ["file.filename", "capture.object", "capture.date_obs", "capture.exposure_s", "capture.filter",
                "quality.hfr_px", "quality.fwhm_arcsec", "quality.eccentricity", "quality.star_count",
                "quality.score", "status.grade"]
# Links and thumbnails point at the web API, which an assistant can't open: view_frames is for that
ALL_FIELDS = [g for g in S.FRAME_GROUPS if g not in ("links", "thumbnail")]

FieldList = Annotated[Optional[Names], Field(description="Fields to return, as groups (`capture`), paths "
                                             "(`quality.hfr_px`, `header.GAIN`) or metric names (`hfr`). `all` for "
                                             "everything except the header. See get_reference.")]
Sort = Annotated[Optional[Names], Field(description="Fields to sort by, `-` for descending, e.g. [\"-hfr\"]. "
                                                    "Default: newest first.")]


def _frames(db, frames, fields) -> list:
    """Frames as nested data with just `fields`."""
    sel = _selection(fields)
    ctx = api._Ctx("", db, sel).load_sequence(db, frames)
    return [{k: v for k, v in clean(api.frame_dict(f, ctx)).items() if v != {}} for f in frames]


def _selection(fields) -> dict:
    paths = [_path(f, groups=True) for f in fields or FRAME_FIELDS]
    paths = [p for f in paths for p in (ALL_FIELDS if f in ("all", "*") else [f])]
    return api.parse_selection(",".join(paths), None) if paths else {}


def _caption(f) -> str:
    parts = [f"Frame {f.id}", f.object, f.filter, f"{f.exptime:g} s" if f.exptime is not None else None,
             (f.date_obs or "")[:16].replace("T", " ") or None,
             f"HFR {f.median_hfr:.2f}" if f.median_hfr is not None else None,
             f"ecc {f.eccentricity:.2f}" if f.eccentricity is not None else None,
             f"{f.star_count} stars" if f.star_count is not None else None, core_grade(f)]
    return " · ".join(p for p in parts if p)


def core_grade(f) -> Optional[str]:
    return _core()._GRADE_NAME.get(f.rejected)


# ── Reading: overview and reference ───────────────────────────────────────────
class Overview(Out):
    frames: int
    integration_hours: float = Field(..., description="Light frames only.")
    can_write: bool = Field(..., description="Whether this connection may change anything.")


@tool("Catalog overview", Overview)
def get_overview():
    """What the catalog holds: frame counts, integration time, date range, biggest targets, filters, cameras,
    telescopes, and how much is analyzed, solved and graded. A good first call."""
    keys = ("object", "filter", "instrume", "telescop")
    with session() as db:
        # One pass over the table, grouped finely enough to add everything up from it
        groups = db.query(
            FitsFile.imagetyp, *(getattr(FitsFile, k) for k in keys), func.count(FitsFile.id).label("frames"),
            func.sum(FitsFile.exptime).label("sec"), func.min(FitsFile.date_obs).label("first"),
            func.max(FitsFile.date_obs).label("last"), func.count(FitsFile.median_hfr).label("analyzed"),
            func.sum(func.iif(FitsFile.solved == 1, 1, 0)).label("plate_solved"),
            func.sum(func.iif(FitsFile.rejected == 0, 1, 0)).label("accepted"),
            func.sum(func.iif(FitsFile.rejected == 1, 1, 0)).label("rejected"),
        ).filter(FitsFile.index_error.is_(None)).group_by(FitsFile.imagetyp, *(getattr(FitsFile, k) for k in keys)).all()
        lights = [g for g in groups if g.imagetyp == IMAGE_TYPES["light"]]
        by_type = defaultdict(int)
        for g in groups:
            by_type[g.imagetyp or "unknown"] += g.frames

        def split(key, limit=25):
            found = defaultdict(lambda: [0, 0.0])
            for g in lights:
                if name := getattr(g, key):
                    found[name][0] += g.frames
                    found[name][1] += g.sec or 0
            top = sorted(found.items(), key=lambda kv: -kv[1][1])[:limit]
            return [{"name": name, "frames": n, "integration_sec": sec} for name, (n, sec) in top]

        return {
            "frames": sum(g.frames for g in groups), "integration_sec": sum(g.sec or 0 for g in lights),
            "by_image_type": dict(by_type),
            "lights": {**{k: sum(getattr(g, k) for g in lights) for k in ("frames", "analyzed", "plate_solved", "accepted",
                                                                         "rejected")},
                       "first": min((g.first for g in lights if g.first), default="")[:10] or None,
                       "last": max((g.last for g in lights if g.last), default="")[:10] or None},
            "target_count": len({g.object for g in lights if g.object}), "top_targets": split("object", 15),
            "filters": split("filter"), "cameras": split("instrume"), "telescopes": split("telescop"),
            "custom_targets": db.query(Target).count(), "saved_queries": db.query(SavedQuery).count(),
            "folders": db.query(WatchedPath).count(),
            "unreadable_files": db.query(FitsFile).filter(FitsFile.index_error.isnot(None)).count(),
            "site": _core().get_site_default(db) or "not set", "can_write": can_write()}


def _reference(topic: str) -> str:
    if topic == "fields":
        lines = [f"- {f['path']} ({f['type']}{', sortable' if f['sortable'] else ''}): {f['description'] or ''}".rstrip(": ")
                 for f in api.field_catalog()["fields"] if f["path"].split(".")[0] not in ("links", "thumbnail")]
        return ("Fields of a frame. A whole group (`quality`) can be asked for by its name. `sequence` compares a frame "
                "with the rest of its imaging session.\n" + "\n".join(lines)).replace("GET /fields", "get_reference")
    text = api.DESCRIPTION
    expressions = text[text.index("```\nhfr <"):text.index("## Pagination")].strip()
    return ("`where` is an expression evaluated for every frame that matches the other filters. Examples:\n\n"
            + expressions + "\n\nText comparisons ignore case. A frame that lacks a metric fails any comparison with it.")


@tool("Expression and field reference")
def get_reference(topic: Annotated[Literal["expressions", "fields"], Field(
        description="`expressions`: variables, functions and operators for `where`. `fields`: every frame field for "
                    "`fields` and `sort`, with its meaning and unit.")]):
    """How to write `where` expressions, or what every frame field means."""
    return text_reply(_reference(topic))


# ── Reading: frames ───────────────────────────────────────────────────────────
class FrameList(Page):
    frames: List[Dict[str, Any]] = Field(..., description="Values that are unknown are left out.")


@tool("Search frames", FrameList)
def search_frames(filters: Filters = None, fields: FieldList = None, sort: Sort = None,
                  limit: Limit = 25, offset: Offset = 0):
    """List frames with their metadata and metrics. For totals, averages or comparisons use summarize_frames
    instead of reading many pages."""
    with session() as db:
        sel = _selection(fields)
        picked = Selection(db, filters)
        total, frames = picked.page(_order(sort), offset, limit, "header" in sel)
        return page("frames", _frames(db, frames, fields), total, offset, note=picked.note())


GROUPS = {
    "object": lambda r: r.object, "filter": lambda r: r.filter, "camera": lambda r: r.instrume,
    "telescope": lambda r: r.telescop, "image_type": lambda r: r.imagetyp,
    "night": lambda r: (r.date_obs or "")[:10] or None, "month": lambda r: (r.date_obs or "")[:7] or None,
    "year": lambda r: (r.date_obs or "")[:4] or None, "exposure_s": lambda r: r.exptime,
    "gain": lambda r: r.gain, "binning": lambda r: r.xbinning,
    "sensor_temp_c": lambda r: None if r.ccd_temp is None else round(r.ccd_temp),
    "grade": lambda r: core_grade(r) or "unmarked", "folder": lambda r: os.path.dirname(r.path.replace("\\", "/")),
}
METRICS = ("hfr", "fwhm", "fwhm_arcsec", "psf_fwhm", "eccentricity", "trail_score", "stars", "quality", "background",
           "star_flux", "empty_cells", "bg_spread", "bg_dip", "streaks", "altitude", "airmass", "moonsep", "moonillum",
           "ccd_temp", "coord_sep")


def _summary(rows, metrics, spread: bool) -> dict:
    rejected = [float(r.exptime or 0) for r in rows if r.rejected == 1]
    out = {"frames": len(rows), "integration_sec": sum(float(r.exptime or 0) for r in rows),
           "rejected": len(rejected), **({"rejected_integration_sec": sum(rejected)} if rejected else {}),
           "nights": len({r.date_obs[:10] for r in rows if r.date_obs})}
    for name in metrics:
        attr = _core().QUERY_VARS[name].key
        v = np.array([x for r in rows if (x := getattr(r, attr)) is not None], dtype=float)
        v = v[np.isfinite(v)]
        if v.size == 0:
            continue
        median = float(np.median(v))
        out[name] = {"median": median, "mad": float(np.median(np.abs(v - median))), "min": float(v.min()),
                     "max": float(v.max()), "measured": int(v.size)} if spread else median
    return out


class FrameSummary(Page):
    overall: Dict[str, Any] = Field(..., description="The whole selection; metrics are medians.")
    groups: List[Dict[str, Any]]


@tool("Summarize frames", FrameSummary)
def summarize_frames(
        filters: Filters = None,
        group_by: Annotated[Optional[Annotated[List[Literal[tuple(GROUPS)]], BeforeValidator(_to_list)]], Field(
            description="Split by these, e.g. [\"night\", \"filter\"]. Omit for overall figures only.")] = None,
        metrics: Annotated[Optional[Annotated[List[Literal[METRICS]], BeforeValidator(_to_list)]], Field(
            description="Default: hfr, fwhm_arcsec, eccentricity, stars, quality. [] for none, which keeps long lists "
                        "short.")] = None,
        spread: Annotated[bool, Field(description="Also return mad, min, max and the number measured per "
                                                  "metric.")] = False,
        sort: Annotated[str, Field(description="integration, frames, group, or a metric; `-` for "
                                               "descending.")] = "-integration",
        limit: Limit = 50, offset: Offset = 0):
    """Frame counts, integration time, nights and median quality metrics, overall and per group. Answers questions
    like "hours per filter on M 31", "which nights had the best seeing" or "how do my two cameras compare". Rejected
    frames count too; set filters.grade to `not_rejected` for usable integration only."""
    metrics = ["hfr", "fwhm_arcsec", "eccentricity", "stars", "quality"] if metrics is None else list(metrics)
    group_by = list(dict.fromkeys(group_by or []))
    key = sort.lstrip("-+").strip()
    if key not in ("integration", "frames", "group", *METRICS):
        raise ToolError(f"Can't sort by {key!r}. Use integration, frames, group or one of: {', '.join(METRICS)}.")
    if key in METRICS and key not in metrics:
        metrics.append(key)
    with session() as db:
        picked = Selection(db, filters)
        rows = picked.rows()
    groups = defaultdict(list)
    if group_by:
        for r in rows:
            groups[tuple(GROUPS[g](r) for g in group_by)].append(r)

    # Medians take the most time: over every group only when they decide the order
    ranked_by = [key] if key in metrics else []
    out = [(k, _summary(rs, ranked_by, spread)) for k, rs in groups.items()]
    out.sort(key=lambda g: [(v is None, v if isinstance(v, (int, float)) else 0, str(v)) for v in g[0]],
             reverse=key == "group" and sort.startswith("-"))
    note = picked.note()
    if key != "group":
        def value(s):
            v = s.get({"integration": "integration_sec"}.get(key, key))
            return v["median"] if isinstance(v, dict) else v
        have = [g for g in out if value(g[1]) is not None]
        have.sort(key=lambda g: value(g[1]), reverse=sort.startswith("-"))
        if out and not have:
            note = " ".join(filter(None, [note, f"None of these frames has {key} measured, so the order says nothing."]))
        out = have + [g for g in out if value(g[1]) is None]
    items = [{**dict(zip(group_by, k)), **_summary(groups[k], metrics, spread)} for k, _ in out[offset:offset + limit]]
    return page("groups", items, len(out), offset, overall=_summary(rows, metrics, spread), note=note)


class FrameDetail(Out):
    id: int


FrameId = Annotated[int, Field(description="Frame id from search_frames.")]


@tool("Get frame details", FrameDetail)
def get_frame(frame_id: FrameId, include: Annotated[
        Optional[Annotated[List[Literal["session", "header", "diagnostics"]], BeforeValidator(_to_list)]],
        Field(description="Extras. `session`: how it compares with its imaging session (clouds, dew, stray light). "
                          "`header`: every FITS keyword. `diagnostics`: measured stars, screening grid, satellite "
                          "trails.")] = None):
    """Everything known about one frame: file, capture settings, pointing, plate solution, quality metrics, observing
    conditions and grade."""
    include = include or []
    with session() as db:
        f = api._get_frame_or_404(db, frame_id, "header" in include)
        fields = ALL_FIELDS + [{"session": "sequence", "header": "header"}[i] for i in include if i != "diagnostics"]
        out = _frames(db, [f], fields)[0]
        if "diagnostics" in include:
            if f.diagnostics_json:
                d = json.loads(f.diagnostics_json)
                stars = d.get("stars") or []
                d["stars"] = {"columns": ["x", "y", "a", "b", "theta_deg", "code", "used"], "listed": min(len(stars), 100),
                              "total": len(stars), "codes": "0 clean, 1 saturated, 2 edge, 3 blended", "rows": stars[:100]}
                out["diagnostics"] = d
            else:
                out["note"] = "No diagnostics are stored for this frame: it " + (
                    "hasn't been analyzed." if f.median_hfr is None else "was analyzed by an older version of fitsql.")
        out = clean(out)
        header = out.get("header")
        if header and len(_dumps(out)) > MAX_CHARS:          # HISTORY / COMMENT cards of processed files
            for k in sorted(header, key=lambda k: -len(str(header[k]))):
                header[k] = f"{str(header[k])[:200]}…"
                if len(_dumps(out)) <= MAX_CHARS:
                    break
        return out


# ── Reading: images ───────────────────────────────────────────────────────────
class Images(Out):
    frames: List[Dict[str, Any]]


def _jpeg(im, limit=700_000) -> bytes:
    data = b""
    for quality in (88, 75, 60):
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=quality)
        data = buf.getvalue()
        if len(data) <= limit:
            break
    return data


def _image(data: bytes) -> ImageContent:
    return ImageContent(type="image", data=base64.b64encode(data).decode(), mime_type="image/jpeg")


def _open_rgb(path):
    from PIL import Image
    with Image.open(path) as im:
        return im.convert("L" if im.mode == "L" else "RGB")


def _contact_sheet(tiles):
    """Thumbnails in a grid, each labelled with its frame id."""
    from PIL import Image, ImageDraw, ImageFont
    cols = min(4, max(1, math.ceil(math.sqrt(len(tiles)))))
    w, h, bar = 384, 288, 26
    sheet = Image.new("RGB", (cols * w, math.ceil(len(tiles) / cols) * (h + bar)), (16, 18, 26))
    draw, font = ImageDraw.Draw(sheet), ImageFont.load_default(18)
    for i, (label, path) in enumerate(tiles):
        x, y = (i % cols) * w, (i // cols) * (h + bar)
        draw.text((x + 6, y + 2), label, fill=(235, 238, 245), font=font)
        if path:
            im = _open_rgb(path).convert("RGB")
            im.thumbnail((w - 4, h - 4))
            sheet.paste(im, (x + (w - im.width) // 2, y + bar + (h - im.height) // 2))
        else:
            draw.text((x + 6, y + bar + 8), "no image", fill=(150, 156, 170), font=font)
    return sheet


@tool("View frames", Images, reads_files=True)
def view_frames(
        frame_ids: Annotated[Ids, Field(min_length=1, max_length=24, description="Up to 4 previews, 8 thumbnails or 24 "
                                                                                 "on a contact sheet.")],
        size: Annotated[Literal["thumbnail", "preview", "contact_sheet"], Field(
            description="thumbnail: 512 px each. preview: about 1500 px each, rendered from the file, so the first time "
                        "takes seconds. contact_sheet: all in one picture, labelled with frame ids; best for comparing "
                        "or culling many.")] = "thumbnail"):
    """Look at frames as auto-stretched images. Each is stretched on its own, so brightness doesn't compare between
    frames; shapes, clouds, gradients, trails and framing do."""
    most = {"thumbnail": 8, "preview": 4, "contact_sheet": 24}[size]
    if len(frame_ids) > most:
        raise ToolError(f"At most {most} frames at once with size={size!r}"
                        + ("." if size == "contact_sheet" else "; contact_sheet takes up to 24."))
    with session() as db:
        frames = api.load_frames(db, dict.fromkeys(frame_ids))
        missing = sorted(set(frame_ids) - {f.id for f in frames})
        if not frames:
            raise ToolError(f"No such frame: {', '.join(map(str, missing))}.")
        info, blocks = [], []
        if size == "contact_sheet":
            sheet = _contact_sheet([(f"{f.id} {f.filter or ''} {(f.date_obs or '')[5:16].replace('T', ' ')}",
                                     api._thumb_file(f)) for f in frames])
            blocks.append(_image(_jpeg(sheet)))
            info = [{"id": f.id, "caption": _caption(f), "has_image": bool(api._thumb_file(f))} for f in frames]
        else:
            for f in frames:
                path, note = api._thumb_file(f), None
                if size == "preview":
                    try:
                        path = _core().cached_preview(f.id, IMAGE_PX, db)
                    except _core().PreviewError as e:
                        note = f"{e.message}; showing the thumbnail" if path else e.message
                entry = {"id": f.id, "caption": _caption(f), "has_image": bool(path), "note": note}
                info.append(entry)
                if path:
                    im = _open_rgb(path)
                    entry["shown_px"] = list(im.size)
                    blocks += [TextContent(type="text", text=entry["caption"]), _image(_jpeg(im))]
        return reply({"frames": info, "not_found": missing or None}, *blocks)


@tool("View frame at 100%", Images, reads_files=True)
def view_frame_detail(
        frame_id: FrameId,
        x: Annotated[Optional[int], Field(ge=0, description="Centre of the crop in frame pixels; default the middle.")] = None,
        y: Annotated[Optional[int], Field(ge=0)] = None,
        size: Annotated[int, Field(ge=128, le=1536, description="Width and height of the crop, pixels.")] = 768,
        corners: Annotated[bool, Field(description="Instead of one crop, show the centre, corners and edges side by side "
                                                   "to judge tilt, field curvature and backfocus.")] = False):
    """Look at a frame's actual pixels: star shapes, focus, tilt, noise. Reads the whole file, so the first look at a
    frame takes a few seconds."""
    from PIL import Image
    with session() as db:
        f = api._get_frame_or_404(db, frame_id)
        _, frame = _core()._peep_frame(frame_id, db)
        caption = _caption(f)
    h, w = frame.shape[:2]
    if corners:
        n, gap = min(400, w // 3, h // 3), 6
        im = Image.new("RGB", (3 * n + 2 * gap, 3 * n + 2 * gap), (70, 90, 200))
        for i, y0 in enumerate((0, (h - n) // 2, h - n)):
            for j, x0 in enumerate((0, (w - n) // 2, w - n)):
                tile = Image.fromarray(np.ascontiguousarray(frame[y0:y0 + n, x0:x0 + n])).convert("RGB")
                im.paste(tile, (j * (n + gap), i * (n + gap)))
        shown = {"layout": "3x3: corners, edge middles and centre", "tile_px": n}
    else:
        if (x is not None and x >= w) or (y is not None and y >= h):
            raise ToolError(f"That is outside the frame, which is {w} × {h} pixels.")
        cw, ch = min(size, w), min(size, h)
        x0 = min(max(0, (w // 2 if x is None else x) - cw // 2), w - cw)
        y0 = min(max(0, (h // 2 if y is None else y) - ch // 2), h - ch)
        im = Image.fromarray(np.ascontiguousarray(frame[y0:y0 + ch, x0:x0 + cw]))
        shown = {"box": [x0, y0, x0 + cw, y0 + ch]}
    return reply({"frames": [{"id": frame_id, "caption": caption, "frame_px": [w, h], **shown}]},
                 _image(_jpeg(im, 1_000_000)))


# ── Reading: targets, sessions, calibration ───────────────────────────────────
class TargetPage(Page):
    targets: List[Dict[str, Any]]


@tool("List targets", TargetPage)
def list_targets(
        kind: Annotated[Literal["object", "custom"], Field(
            description="object: one entry per OBJECT header name. custom: sky positions the user defined; frames count "
                        "when they cover the position, whatever their OBJECT says.")] = "object",
        query: Annotated[Optional[str], Field(description="Only names containing this; case and spaces are "
                                                          "ignored.")] = None,
        detail: Annotated[Literal["full", "hours"], Field(description="hours: just the hours per filter, to compare many "
                                                                      "targets at once.")] = "full",
        limit: Limit = 30, offset: Offset = 0):
    """Imaged targets with integration time per filter, nights, date range and average quality; most integration
    first. Hours include rejected frames, which `rejected` counts."""
    with session() as db:
        found = (_core().list_targets(db) if kind == "object" else _core().list_user_targets(True, db))["targets"]
    for t in found:
        del t["expression"]                 # filters.object and filters.target_id do the same
    if query:
        found = [t for t in found if _key(query) in _key(t.get("object") or t.get("name") or "")]
    if detail == "hours":
        found = [{**{k: t[k] for k in ("id", "name", "object") if k in t}, "integration_sec": t["integration_sec"],
                  "hours_by_filter": {f["filter"]: round(f["integration_sec"] / 3600, 2) for f in t["filters"]},
                  "rejected": t["rejected"]} for t in found]
    return _slice("targets", found, limit, offset)


class TargetNights(Page):
    nights: List[Dict[str, Any]]


@tool("Get target details", TargetNights)
def get_target(
        object: Annotated[Optional[Names], Field(min_length=1, description="Target name; spelling variants and * work as in "
                                                             "filters.object.")] = None,
        target_id: Annotated[Optional[int], Field(description="Or the id of a custom target.")] = None,
        limit: Limit = 40, offset: Offset = 0):
    """One target night by night: integration, frame counts and average quality per filter, plus overall totals and
    rigs used. Hours include rejected frames. Newest night first."""
    if (object is None) == (target_id is None):
        raise ToolError("Give either object or target_id.")
    with session() as db:
        picked = Selection(db, FrameFilter(object=object, target_id=target_id))
        about = {"objects": picked.query.object} if object else \
            {"target": _core()._target_dict(db.get(Target, target_id))}
        rows = picked.rows()
    totals = _core()._rollup(rows)
    return _slice("nights", _core().night_breakdown(rows), limit, offset, **about,
                  overall={**totals, "night_count": totals.pop("nights")})


class SessionPage(Page):
    sessions: List[Dict[str, Any]]


@tool("List imaging sessions", SessionPage)
def list_sessions(
        object: Annotated[Optional[str], Field(description="Only targets whose name contains this.")] = None,
        date_from: Annotated[Optional[Date], Field(description="First night, YYYY-MM-DD (UTC).")] = None,
        date_to: Annotated[Optional[Date], Field(description="Last night, inclusive.")] = None,
        limit: Limit = 30, offset: Offset = 0):
    """What was imaged when: light frames grouped by target and night, with integration and average quality per filter.
    Hours include rejected frames. Newest first."""
    last = _core()._date_bound(date_to[:10], end=True) if date_to else None
    with session() as db:
        found = _core().list_sessions(db)["sessions"]
    found = [s for s in found if (not object or _key(object) in _key(s["object"]))
             and (not date_from or s["night"] >= date_from[:10]) and (not last or s["night"] <= last)]
    return _slice("sessions", found, limit, offset, integration_sec=sum(s["integration_sec"] for s in found))


class CalibrationPage(Page):
    summary: Dict[str, Any]
    setups: List[Dict[str, Any]]


@tool("Check calibration coverage", CalibrationPage)
def get_calibration_report(
        problems_only: Annotated[bool, Field(description="Leave out setups with darks and fresh flats.")] = False,
        camera: Annotated[Optional[str], Field(description="Only cameras whose name contains this.")] = None,
        limit: Limit = 30, offset: Offset = 0):
    """Which light setups (camera, gain, offset, exposure, filter, temperature) have matching darks, flats and bias
    frames in the catalog, and which don't. Problems come first."""
    with session() as db:
        r = _core().calibration_report(db, _names(db, FitsFile.instrume, "camera", [camera], partial=True) if camera else None)
    found = [s for s in r["setups"] if not problems_only or s["missing"] or s["stale_flats"]]
    return _slice("setups", found, limit, offset, summary=r["summary"], calibration_frames=r["calibration_frames"],
                  tolerances=r["tolerances"])


# ── Reading: saved queries, folders, status, export ───────────────────────────
class SavedQueries(Page):
    queries: List[Dict[str, Any]]


@tool("List saved queries", SavedQueries)
def list_saved_queries(limit: Limit = 100, offset: Offset = 0):
    """Selections the user saved in the app's Selector. Run one by passing its id as filters.saved_query_id."""
    with session() as db:
        return _slice("queries", _core().list_queries(db), limit, offset)


class Folders(Out):
    folders: List[Dict[str, Any]] = Field(..., description="Library folders fitsql scans.")


@tool("List library folders", Folders, reads_files=True)
def list_folders(browse: Annotated[Optional[str], Field(
        description="Also list what is inside this directory on the server, to find a folder to add. `/` shows where "
                    "browsing can start.")] = None):
    """The folders fitsql watches for frames, with how many frames each holds and whether it is reachable."""
    with session() as db:
        counts = dict(db.query(FitsFile.watched_path_id, func.count(FitsFile.id)).group_by(FitsFile.watched_path_id).all())
        out = {"folders": [{**p, "frames": counts.get(p["id"], 0), "reachable": os.path.isdir(p["path"])}
                           for p in _core().list_paths(db)]}
    if browse is not None:
        found = _core().browse(None if browse.strip() in ("", "/") else browse.strip())
        out["browse"] = {**found, "dirs": [d["path"] for d in found["dirs"][:300]], "dir_count": len(found["dirs"])}
    return out


class Status(Out):
    queue: Dict[str, Any]


@tool("Get system status", Status, reads_files=True)
def get_system_status():
    """Progress of background jobs (scans, analysis, plate solving), number of workers, plate-solver readiness, and the
    settings that affect results: observing site, export path mapping, screening thresholds."""
    with session() as db:
        queue = _core().queue_status()
        queue["sample"] = [os.path.basename(str(j.get("path") or j.get("id") or "")) + f" ({j.get('op')})"
                           for j in queue.get("sample", [])[:5] if isinstance(j, dict)] or None
        if not queue["available"]:
            queue["note"] = "The job queue (Redis) can't be reached; scans, analysis and solving won't run."
        elif not queue.get("workers"):
            queue["note"] = "No worker is running, so queued jobs wait."
        solver = _core()._solver_status(db)
        return {"queue": queue,
                "plate_solver": {"ready": solver["available"], "seiza": solver["seiza"]["available"],
                                 "astap": solver["astap"]["available"]},
                "site": _core().get_site_default(db) or "not set", "export_path_map": _core().read_export_map(db),
                "thresholds": {"trailed": config.TRAIL_THRESHOLD, "occluded": config.OCCLUDED_THRESHOLD,
                               "shadow": config.SHADOW_THRESHOLD, "session_gap_hours": config.SEQ_GAP_HOURS}}


@dataclass(frozen=True)
class Download:
    filename: str
    media_type: str
    data: bytes
    expires: float


class Downloads:
    """Exported files waiting to be fetched, in memory. Each has an address nobody can guess
    (see mcp_server.download)."""
    MINUTES, MAX_BYTES = 30, 100_000_000

    def __init__(self):
        self._files, self._lock = OrderedDict(), threading.Lock()

    def _tidy(self, room=0):
        now = time.monotonic()
        for key in [k for k, f in self._files.items() if f.expires < now]:
            del self._files[key]
        while self._files and sum(len(f.data) for f in self._files.values()) + room > self.MAX_BYTES:
            self._files.popitem(last=False)

    def add(self, filename: str, media_type: str, text: str) -> str:
        """Keep a file; returns its address."""
        data, key = text.encode(), secrets.token_urlsafe(32)
        with self._lock:
            self._tidy(len(data))
            self._files[key] = Download(filename, media_type, data, time.monotonic() + self.MINUTES * 60)
        c = caller.get()
        return f"{c.address if c else 'http://localhost'}{mcp_auth.MCP_PATH}/exports/{key}/{filename}"

    def get(self, key: str) -> Optional[Download]:
        with self._lock:
            self._tidy()
            return self._files.get(key)


downloads = Downloads()
MAX_EXPORT_CHARS = 50_000_000


@tool("Export frames")
def export_frames(
        filters: Filters = None,
        format: Annotated[Literal["paths", "csv", "xpsm"], Field(
            description="paths: one file path per line. csv: a table of `fields`. xpsm: a ready PixInsight "
                        "FastIntegration process icon.")] = "paths",
        fields: FieldList = None,
        reference: Annotated[Literal["max_fov", "min_fov", "max_scale", "min_scale"], Field(
            description="xpsm: which sharp frame to register to.")] = "max_fov",
        sort: Sort = None,
        limit: Annotated[Optional[int], Field(ge=1, le=100_000, description="Default: all of them.")] = None,
        offset: Offset = 0):
    """A selection as a file: gives the user a download link (valid for 30 minutes) and returns the content too, or its
    beginning when it is long. Paths are translated to the user's own computer when an export mapping is set. paths and
    xpsm leave out frames the user rejected; csv has them all."""
    with session() as db:
        rows = Selection(db, filters).rows(_order(sort))
        if format != "csv":
            rows = [r for r in rows if r.rejected != 1]
        total = len(rows)
        rows = rows[offset:][:limit]
        if not rows:
            raise ToolError("No frames to export: nothing matches" + (f" from offset {offset}." if offset else "." if
                            format == "csv" else ", or all matches are rejected."))
        if format == "csv":
            lines, name, kind = _csv_lines(db, [r.id for r in rows], fields), "frames.csv", "text/csv; charset=utf-8"
        else:
            exports = _core().read_export_map(db)
            paths = {r.id: _core()._rewrite_path(r.path, exports["src"], exports["dst"]) for r in rows}
            lines, name, kind = list(paths.values()), "frames.txt", "text/plain; charset=utf-8"
    count = f"{len(rows)} of {total} frames" + (f", from offset {offset}" if offset else "") + (
        f" (more with offset={offset + len(rows)})" if offset + len(rows) < total else "")
    if format == "xpsm":
        xml = _core().build_xpsm(paths[_core().pick_reference(rows, reference).id], lines)
        link = downloads.add("FastIntegration.xpsm", "application/xml", xml)
        short = len(xml) <= MAX_CHARS
        return text_reply(f"FastIntegration.xpsm for {count}, to open in PixInsight. Download (valid for "
                          f"{Downloads.MINUTES} minutes): {link}", *([xml] if short else []))
    text = "\n".join(lines) + "\n"
    link = downloads.add(name, kind, text)
    head = f"{count}. Download {name} (valid for {Downloads.MINUTES} minutes): {link}"
    if len(text) <= MAX_CHARS:
        return text_reply(head, text.rstrip("\n"))
    shown, size = [], 0
    for line in lines:
        size += len(line) + 1
        if len(shown) > 1 and size > MAX_CHARS // 4:
            break
        shown.append(line)
    n = len(shown) - (format == "csv")
    return text_reply(f"{head}\nToo long to show here in full: below are the first {n}. The file has everything; to read "
                      f"on here, use limit with offset={offset + n}.", "\n".join(shown))


def _csv_lines(db, ids: list, fields) -> list:
    """A header line and one line per frame, with every field asked for, known or not."""
    sel = _selection(fields)
    columns, lines, size = {}, [], 0                 # column name -> position; (columns filled, line)
    for i in range(0, len(ids), 1000):
        frames = api.load_frames(db, ids[i:i + 1000], "header" in sel)
        ctx = api._Ctx("", db, sel).load_sequence(db, frames)
        for f in frames:
            row = _flat(api.frame_dict(f, ctx))
            for name in row:                         # only header keywords differ from frame to frame
                columns.setdefault(name, len(columns))
            line = _csv_line([clean(row.get(name)) for name in columns])
            size += len(line)
            lines.append((len(columns), line))
        db.expunge_all()
        if size > MAX_EXPORT_CHARS:
            raise ToolError("That makes too large a file. Ask for fewer fields, or export in parts with limit and offset.")
    return [_csv_line(columns)] + [line + "," * (len(columns) - n) for n, line in lines]


def _flat(d: dict, prefix="") -> dict:
    out = {}
    for k, v in d.items():
        out |= _flat(v, f"{prefix}{k}.") if isinstance(v, dict) else {f"{prefix}{k}": v}
    return out


def _csv_line(values) -> str:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="").writerow(values)
    return buf.getvalue()


# ── search / fetch: the pair ChatGPT's research modes look for ────────────────
class SearchResult(BaseModel):
    id: str
    title: str
    url: str


class SearchResults(BaseModel):
    results: List[SearchResult]


class Document(BaseModel):
    id: str
    title: str
    text: str
    url: str
    metadata: Dict[str, Any] = {}


def _link(page_name: str) -> str:
    c = caller.get()
    return f"{c.links if c else 'http://localhost'}/#/{page_name}"


@tool("Find anything by name", SearchResults)
def search(query: Annotated[str, Field(min_length=1, max_length=300, description="A target, filename, saved query, night "
                                       "(YYYY-MM-DD) or frame id.")]):
    """Look something up by name. Returns ids for fetch. To filter frames by metadata or metrics use search_frames."""
    text = query.strip()
    key = _key(text)
    words = [_key(w) for w in re.split(r"[\s,;]+", text) if w]
    if any(len(w) == 1 for w in words):      # the M of M 31 is in too many names
        words = []
    found = []

    def hit(kind, ident, title, page_name, name=""):
        name = _key(name)                    # best matches first: the name itself, then names that contain the text
        found.append(((0, 0) if name in ("", key) else (1, 0) if key in name else (2, -len(name)),
                      {"id": f"{kind}:{ident}", "title": title, "url": _link(page_name)}))

    def matches(name):
        name = _key(name or "")
        if not name or key in name or (words and all(w in name for w in words)):
            return bool(name)
        # The text mentions it, as in "M 31 Ha", which doesn't mention M 3
        return bool(re.search(r"(?<!\w)" + r"\s*".join(map(re.escape, name)) + (r"(?!\d)" if name[-1].isdigit() else ""),
                              text.casefold()))

    with session() as db:
        for t in _core().list_targets(db)["targets"]:
            if matches(t["object"]):
                hit("object", t["object"], f"{t['object']}: {t['integration_sec'] / 3600:.1f} h, {t['frames']} light frames",
                    "targets", t["object"])
        for t in db.query(Target).order_by(Target.name).all():
            if matches(t.name):
                hit("target", t.id, f"Custom target {t.name}", "targets", t.name)
        for q in db.query(SavedQuery).order_by(SavedQuery.name).all():
            if matches(q.name) or matches(f"{q.folder} {q.name}"):
                hit("query", q.id, f"Saved query {q.name}", "selector", q.name)
        for night in re.findall(r"\d{4}-\d{2}-\d{2}", text)[:3]:
            n = _core()._lights(db).filter(FitsFile.date_obs.startswith(night)).count()
            if n:
                hit("night", night, f"Night of {night}: {n} light frames", "sessions")
        frames = db.query(FitsFile.id, FitsFile.filename, FitsFile.object, FitsFile.filter)
        conditions = [FitsFile.filename.contains(text, autoescape=True)] if len(text) > 3 else []
        if re.fullmatch(r"[0-9]+", text):
            conditions.append(FitsFile.id == int(text[:15]))
        if conditions:
            for f in frames.filter(or_(*conditions)).order_by(FitsFile.date_obs.desc()).limit(20).all():
                hit("frame", f.id, f"Frame {f.filename}", "catalog",
                    "" if str(f.id) == text else f.filename)
    return {"results": [r for _, r in sorted(found, key=lambda f: f[0])[:40]]}


@tool("Fetch an item", Document)
def fetch(id: Annotated[str, Field(description="An id from search, e.g. `object:M 31` or `frame:123`.")]):
    """The full record behind a search result: a target night by night, a frame, a night or a saved query."""
    kind, _, ident = id.partition(":")
    ident = ident.strip()
    if kind not in ("object", "target", "query", "night", "frame") or not ident or \
            (kind in ("target", "query", "frame") and not re.fullmatch(r"[0-9]{1,18}", ident)):
        raise ToolError(f"Unknown id {id!r}. Use an id that search returned.")
    if kind == "frame":
        title, page_name, data = f"Frame {ident}", "catalog", get_frame(int(ident), ["session"])
    elif kind == "night":
        title, page_name = f"Night of {ident}", "sessions"
        data = list_sessions(None, ident, ident, 100, 0)
    elif kind == "query":
        with session() as db:
            saved = api._saved_or_404(db, int(ident))
        title, page_name = f"Saved query {saved['name']}", "selector"
        data = {**saved, "frames": search_frames(FrameFilter(saved_query_id=int(ident)), None, None, 50, 0)}
    else:
        data = get_target([ident], None, 100, 0) if kind == "object" else \
            get_target(None, int(ident), 100, 0)
        title = ident if kind == "object" else f"Custom target {data['target']['name']}"
        page_name = "targets"
    data = clean(data)
    return {"id": id, "title": title, "text": _dumps(data), "url": _link(page_name), "metadata": {"kind": kind}}


# ── Changing: grades, queries, targets ────────────────────────────────────────
Expected = Annotated[Optional[int], Field(ge=0, description="How many frames you expect the filters to match, from "
                                          "search_frames' total. Required unless the filters are just frame_ids; "
                                          "nothing happens when it differs.")]


class Graded(Out):
    grade: str
    matched: int
    changed: int


def _update_grades(db, ids: list, value):
    for i in range(0, len(ids), 500):
        db.query(FitsFile).filter(FitsFile.id.in_(ids[i:i + 500])).update({"rejected": value}, synchronize_session=False)
    db.commit()


@tool("Grade frames", Graded, write=True, idempotent=True)
def grade_frames(filters: Annotated[FrameFilter, Field(description="Which frames, most simply {\"frame_ids\": [...]}.")],
                 grade: Annotated[Literal["accepted", "rejected", "unmarked"], Field(
                     description="rejected frames are left out of exports; unmarked removes the grade.")],
                 expected_count: Expected = None):
    """Accept, reject or unmark frames. Only the catalog entry changes, never the file. To undo, grade the frames listed in previous_grades back; above 5000
    changed frames it has only counts."""
    with session() as db:
        picked = Selection(db, filters)
        rows = picked.rows()
        picked.confirm(rows, expected_count, "grade")
        value = _core()._GRADE_VALUE[None if grade == "unmarked" else grade]
        before = defaultdict(list)
        for r in rows:
            if r.rejected != value:
                before[core_grade(r) or "unmarked"].append(r.id)
        changed = [i for ids in before.values() for i in ids]
        _update_grades(db, changed, value)
        listed = len(changed) <= 5000                        # as many as frame_ids takes
        missing = sorted(set(filters.frame_ids or []) - {r.id for r in rows}) if picked.only_ids() else []
        return {"grade": grade, "matched": len(rows), "changed": len(changed), "not_found": missing[:100] or None,
                # What it takes to undo this
                "previous_grades": dict(before) if listed else {k: len(v) for k, v in before.items()}}


class SavedQueryOut(Out):
    id: int
    name: str


@tool("Save a query", SavedQueryOut, write=True)
def save_query(
        name: Annotated[Optional[str], Field(max_length=200, description="Required for a new query.")] = None,
        expression: Annotated[Optional[Expression], Field(description="Same language as `where`; keeps the frames it is true "
                                                               "for.")] = None,
        folder: Annotated[Optional[str], Field(description="Where it is filed, e.g. `Mono/NGC 7000`.")] = None,
        image_type: Annotated[Optional[Literal["light", "dark", "flat", "bias", "any"]], Field(
            description="Default light.")] = None,
        object: Annotated[Optional[str], Field(description="Only targets whose name contains this text. For M 3 "
                                                           "without M 31, use `object == 'M 3'` in the expression.")] = None,
        filter: Annotated[Optional[str], Field(description="One filter name.")] = None,
        telescope: Annotated[Optional[str], Field(description="One telescope.")] = None,
        camera: Annotated[Optional[str], Field(description="One camera.")] = None,
        date_from: Optional[Date] = None, date_to: Optional[Date] = None,
        query_id: Annotated[Optional[int], Field(description="Change this saved query instead of creating one; only what "
                                                 "you give changes, and an empty text clears a condition.")] = None):
    """Save a selection for the app's Selector, or change a saved one. Says how many frames it approves."""
    core = _core()
    given = {"expression": expression, "object": object, "filter": filter, "telescop": telescope, "instrume": camera,
             "date_from": date_from, "date_to": date_to,
             "imagetyp": None if image_type is None else IMAGE_TYPES.get(image_type, "")}
    given = {k: v.strip() for k, v in given.items() if v is not None}
    with session() as db:
        _use_catalog_names(db, given)
        if query_id is None:
            if not (name or "").strip():
                raise ToolError("Give the new query a name.")
            old = {"name": "", "folder": "", "query": {"expression": "", "imagetyp": "Light Frame", "object": "", "filter": "",
                                                       "telescop": "", "instrume": "", "date_from": "", "date_to": ""}}
        else:
            old = api._saved_or_404(db, query_id)
        state = {**old["query"], **given}
        rows = api.saved_query_rows(db, state)               # also proves that the expression works
        objects = sorted({r.object for r in rows if r.object}) if state["object"] else []
        body = core.SavedQueryBody(name=(name or "").strip() or old["name"], query=state,
                                   folder=old["folder"] if folder is None else folder)
        saved = core.create_query(body, db) if query_id is None else core.update_query(query_id, body, db)
        note = None if rows else "Saved, but no frame matches it at the moment."
        if len(objects) > 1:
            note = (f"`object` matches part of the name, here {len(objects)} targets: {', '.join(objects[:15])}"
                    f"{', …' if len(objects) > 15 else ''}. For one of them only, add object == '…' to the expression.")
        return {**saved, "approved_frames": len(rows), "note": note}


def _use_catalog_names(db, given: dict):
    """Saved queries compare names exactly, so store them as the catalog spells them."""
    if given.get("filter"):
        given["filter"] = scanner._normalize_filter(given["filter"]) or given["filter"]
    for key, column, what in (("filter", FitsFile.filter, "filter"), ("telescop", FitsFile.telescop, "telescope"),
                              ("instrume", FitsFile.instrume, "camera")):
        if given.get(key):
            names = _names(db, column, what, [given[key]], partial=what != "filter")
            if given[key] in names:
                continue
            if len(names) > 1:
                raise ToolError(f"A saved query takes one {what}. “{given[key]}” could be: {', '.join(names)}.")
            given[key] = names[0]
    text = given.get("object")               # part of a name, as typed in the Selector
    if not text:
        return
    known = [v for v, in db.query(distinct(FitsFile.object)).filter(FitsFile.object.isnot(None)).all()]
    same = {v for v in known if _key(v) == _key(text)}
    holding = {v for v in known if text.casefold() in v.casefold()}
    if holding and same <= holding:
        return
    names = sorted(same) or _names(db, FitsFile.object, "target", [text], partial=False)
    if len(names) > 1:
        raise ToolError(f"“{text}” stands for several targets here: {', '.join(names[:15])}. Give a text they share, or "
                        "use conditions like object == '…' || object like '…%' in the expression.")
    given["object"] = names[0]


class Deleted(Out):
    deleted: str


@tool("Delete a saved query", Deleted, write=True, destructive=True)
def delete_saved_query(query_id: int):
    """Delete a saved query. Frames aren't affected."""
    with session() as db:
        saved = api._saved_or_404(db, query_id)
        _core().delete_query(query_id, db)
        return {"deleted": saved["name"], "query": saved}      # enough to save it again


class TargetOut(Out):
    id: int
    name: str


@tool("Save a custom target", TargetOut, write=True)
def save_target(
        name: Annotated[Optional[str], Field(max_length=200)] = None,
        ra_deg: Annotated[Optional[float], Field(ge=0, lt=360, description="J2000 degrees (not hours).")] = None,
        dec_deg: Annotated[Optional[float], Field(ge=-90, le=90)] = None,
        radius_deg: Annotated[Optional[float], Field(ge=0, le=90, description="Also count frames centred within this "
                                                                              "distance, for large objects; 0 = none.")] = None,
        notes: Optional[str] = None,
        from_object: Annotated[Optional[str], Field(description="Take the position (and name, unless given) from the "
                                                                "frames with this OBJECT name.")] = None,
        target_id: Annotated[Optional[int], Field(description="Change this target instead of creating one; only what you "
                                                              "give changes.")] = None):
    """Create a custom target (a sky position whose coverage fitsql tracks), or change one."""
    core = _core()
    with session() as db:
        old = {"name": None, "ra": None, "dec": None, "radius_deg": None, "notes": None}
        if target_id is not None:
            t = db.get(Target, target_id)
            if t is None:
                raise ToolError(f"There is no custom target {target_id}.")
            old = core._target_dict(t)
        if from_object:
            rows = Selection(db, FrameFilter(object=[from_object])).rows()
            spots = [(r.wcs_ra, r.wcs_dec) if r.wcs_ra is not None and r.wcs_dec is not None else (r.ra, r.dec) for r in rows]
            spots = np.radians([p for p in spots if None not in p])
            if not len(spots):
                raise ToolError(f"No frame of {from_object} has coordinates yet; plate-solve them first.")
            # Median about the mean direction, so targets near RA 0h don't average to 12h
            mean = np.arctan2(np.sin(spots[:, 0]).mean(), np.cos(spots[:, 0]).mean())
            off = (spots[:, 0] - mean + np.pi) % (2 * np.pi) - np.pi
            old |= {"name": old["name"] or from_object, "ra": float(np.degrees(mean + np.median(off)) % 360),
                    "dec": float(np.degrees(np.median(spots[:, 1])))}
        new = {"name": (name or "").strip() or old["name"], "ra": old["ra"] if ra_deg is None else ra_deg,
               "dec": old["dec"] if dec_deg is None else dec_deg,
               "radius_deg": old["radius_deg"] if radius_deg is None else radius_deg or None,
               "notes": old["notes"] if notes is None else notes.strip() or None}
        if new["name"] is None or new["ra"] is None or new["dec"] is None:
            raise ToolError("A new target needs a name with ra_deg and dec_deg, or from_object.")
        body = core.TargetBody(**new)
        saved = core.create_user_target(body, db) if target_id is None else core.update_user_target(target_id, body, db)
        roll = core._rollup(core.frames_for_target(db, saved["ra"], saved["dec"], saved["radius_deg"]))
        return {**saved, "covered_by": {k: roll[k] for k in ("frames", "integration_sec", "nights")}}


@tool("Delete a custom target", Deleted, write=True, destructive=True)
def delete_target(target_id: int):
    """Delete a custom target. Frames aren't affected."""
    with session() as db:
        t = db.get(Target, target_id)
        if t is None:
            raise ToolError(f"There is no custom target {target_id}.")
        gone = _core()._target_dict(t)
        _core().delete_user_target(target_id, db)
        return {"deleted": gone["name"], "target": gone}


# ── Changing: library folders ─────────────────────────────────────────────────
class FolderOut(Out):
    id: int
    path: str


@tool("Add a library folder", FolderOut, write=True, reads_files=True)
def add_folder(path: Annotated[str, Field(description="Directory on the server; list_folders(browse=…) finds it.")],
               scan: Annotated[bool, Field(description="Index its frames right away.")] = True):
    """Watch another folder for FITS and XISF files, including its subfolders."""
    core = _core()
    path = os.path.normpath(path.strip())
    core.browse(path)                    # refuses what doesn't exist or is outside BROWSE_ROOTS
    with session() as db:
        for p in db.query(WatchedPath).all():
            known = os.path.normpath(p.path)
            if path == known or path.startswith(known.rstrip(os.sep) + os.sep):
                raise ToolError(f"{path} is already covered by library folder {p.id} ({p.path}).")
        added = core.add_path(core.PathCreate(path=path), db)
        out = {**added, "scan": "not started"}
        if scan:
            try:
                core.trigger_scan_one(added["id"], db)
                out["scan"] = "queued"
            except HTTPException as e:
                out["scan"] = f"not started: {e.detail}"
        return out


@tool("Remove a library folder", Deleted, write=True, destructive=True)
def remove_folder(folder_id: int,
                  expected_count: Annotated[Optional[int], Field(ge=0, description="The folder's frame count from "
                                                                                   "list_folders, as confirmation.")] = None):
    """Stop watching a folder and forget its frames, including their grades and metrics. The files stay on disk. Adding
    the folder again re-indexes them but doesn't bring the grades back, so ask the user first."""
    with session() as db:
        p = db.get(WatchedPath, folder_id)
        if p is None:
            raise ToolError(f"There is no library folder {folder_id}. list_folders shows them.")
        path = p.path
        n = db.query(FitsFile).filter(FitsFile.watched_path_id == folder_id).count()
        if n != (expected_count or 0):
            raise ToolError(f"Nothing was removed. {path} holds {n} frames whose grades and metrics would be lost. If the "
                            f"user agrees, call again with expected_count={n}.")
        _core().delete_path(folder_id, db)
        return {"deleted": path, "frames_forgotten": n}


@tool("Remove entries of deleted files", Out, write=True, destructive=True, reads_files=True)
def prune_missing_files(
        dry_run: Annotated[bool, Field(description="Only report what would be removed.")] = True,
        expected_count: Annotated[Optional[int], Field(ge=0, description="With dry_run=false: the number the dry run "
                                                                         "reported.")] = None):
    """Forget catalog entries whose file no longer exists. Folders that can't be reached at the moment are skipped, so an
    offline drive doesn't empty the catalog. Checks every file, which can take a while."""
    with session() as db:
        core = _core()
        # An unmounted share is often still there as an empty directory
        folders = {p.id: p.path for p in db.query(WatchedPath).all()}
        offline = {i for i, p in folders.items() if not _has_entries(p)}
        gone = core.missing_files(db)
        rows = [r for r in gone if r.watched_path_id not in offline]
        out = {"missing": len(rows), "examples": [r.path for r in rows[:20]],
               "skipped_unreachable": {folders[i]: sum(r.watched_path_id == i for r in gone) for i in offline} or None}
        if dry_run:
            return {**out, "removed": 0}
        if expected_count != len(rows):
            raise ToolError(f"Nothing was removed. {len(rows)} files are missing. If the user agrees to forget them, call "
                            f"again with dry_run=false and expected_count={len(rows)}.")
        return {**out, "removed": core.forget_files(db, rows)}


def _has_entries(path: str) -> bool:
    try:
        with os.scandir(path) as it:
            return next(it, None) is not None
    except OSError:
        return False


# ── Changing: background jobs and settings ────────────────────────────────────
class Queued(Out):
    queued: bool


def _enqueue(jobs: list):
    for i in range(0, len(jobs), 500):
        jobqueue.enqueue(jobs[i:i + 500])


@tool("Scan library folders", Queued, write=True, idempotent=True)
def scan_folders(folder_id: Annotated[Optional[int], Field(description="Just this folder; omit for all.")] = None):
    """Look for new and changed files and index them, in the background. Follow progress with get_system_status."""
    core = _core()
    with session() as db:
        if folder_id is not None:
            return {"queued": True, "folder": core.trigger_scan_one(folder_id, db)["path"]}
        n = core.trigger_scan(db)["enqueued"]
        return {"queued": n > 0, "folders": n}


@tool("Re-analyze frames", Queued, write=True, idempotent=True)
def reanalyze_frames(
        scope: Annotated[Literal["missing", "selection", "all"], Field(
            description="missing: light frames without current metrics. selection: the frames in `filters`. all: every "
                        "light frame, which can take many hours.")] = "missing",
        filters: Filters = None):
    """Measure star quality again, in the background; needed after changing the observing site. Follow progress with
    get_system_status."""
    core = _core()
    if (scope == "selection") != (filters is not None):
        raise ToolError("Use filters together with scope='selection'.")
    if scope != "selection":
        core.trigger_reanalyze(scope == "missing")
        return {"queued": True, "scope": scope}
    with session() as db:
        rows = Selection(db, filters).rows()
    core._require_queue()
    _enqueue([{"op": "reanalyze", "id": r.id, "path": r.path} for r in rows])
    return {"queued": bool(rows), "frames": len(rows)}


@tool("Plate-solve frames", Queued, write=True, idempotent=True)
def plate_solve_frames(
        scope: Annotated[Literal["unsolved", "selection", "all"], Field(
            description="unsolved: light frames without a solution. selection: the frames in `filters`. all: every light "
                        "frame again.")] = "unsolved",
        filters: Filters = None):
    """Find the exact sky position, scale and rotation of frames, in the background. Follow progress with
    get_system_status."""
    core = _core()
    if (scope == "selection") != (filters is not None):
        raise ToolError("Use filters together with scope='selection'.")
    with session() as db:
        if scope != "selection":
            core.trigger_platesolve(scope == "unsolved", db)
            return {"queued": True, "scope": scope}
        rows = Selection(db, filters).rows()
        core._require_queue()
        core._require_solver(db)
    _enqueue([{"op": "solve", "id": r.id} for r in rows])
    return {"queued": bool(rows), "frames": len(rows)}


@tool("Clear the job queue", Out, write=True, destructive=True)
def clear_job_queue():
    """Drop all waiting background jobs. Jobs already running finish; the dropped work can be queued again."""
    return _core().queue_flush()


@tool("Change settings", Out, write=True, idempotent=True)
def update_settings(
        latitude: Annotated[Optional[float], Field(ge=-90, le=90, description="Observing site, for frames whose header has "
                                                                              "none.")] = None,
        longitude: Annotated[Optional[float], Field(ge=-180, le=180, description="East is positive.")] = None,
        elevation_m: Annotated[Optional[float], Field(ge=-500, le=9000)] = None,
        export_path_from: Annotated[Optional[str], Field(description="Path prefix on the server that exports replace; empty "
                                                                     "text removes the mapping.")] = None,
        export_path_to: Annotated[Optional[str], Field(description="What it becomes on the user's computer, e.g. "
                                                                   "`P:\\astro`.")] = None):
    """Set the observing site or the export path mapping; only what you give changes. A new site affects altitude and moon
    data of frames analyzed from then on."""
    core = _core()
    with session() as db:
        if (latitude is None) != (longitude is None):
            raise ToolError("Give latitude and longitude together.")
        if latitude is not None or elevation_m is not None:
            old = core.get_site_default(db) or {}
            if latitude is None and not old:
                raise ToolError("No site is set yet: give latitude and longitude too.")
            core.write_site(core.SiteConfig(lat=old.get("lat") if latitude is None else latitude,
                                            lon=old.get("lon") if longitude is None else longitude,
                                            elev=old.get("elev") if elevation_m is None else elevation_m), db)
        if export_path_from is not None or export_path_to is not None:
            core.write_export_map(core.ExportMap(
                src=get_config(db, "export_map_from") if export_path_from is None else export_path_from,
                dst=get_config(db, "export_map_to") if export_path_to is None else export_path_to), db)
        return {"site": core.get_site_default(db), "export_path_map": core.read_export_map(db)}


# ── Resources and prompts ─────────────────────────────────────────────────────
def register(server):
    for t in _registry:
        server._tool_manager._tools[t.name] = t

    for topic, title in (("expressions", "Selection expression language"), ("fields", "Frame fields")):
        server.resource(f"fitsql://reference/{topic}", name=f"reference_{topic}", title=title, mime_type="text/markdown",
                        description=f"{title}: the text of get_reference.")(functools.partial(_reference, topic))

    @server.resource("fitsql://frames/{frame_id}", name="frame", title="Frame", mime_type="application/json",
                     description="Everything known about one frame, by id.")
    def frame_resource(frame_id: str) -> str:
        try:
            return _dumps(clean(get_frame(int(frame_id), ["header"])))
        except (ValueError, api.ApiException):
            raise ResourceNotFoundError(f"No frame {frame_id[:40]}")

    @server.resource("fitsql://frames/{frame_id}/thumbnail", name="frame_thumbnail", title="Frame thumbnail",
                     mime_type="image/jpeg", description="Auto-stretched JPEG of one frame, up to 512 px.")
    def thumbnail_resource(frame_id: str) -> bytes:
        with session() as db:
            frames = api.load_frames(db, [int(frame_id)]) if frame_id.isdigit() else []
            path = api._thumb_file(frames[0]) if frames else None
        if not path:
            raise ResourceNotFoundError(f"No thumbnail for frame {frame_id[:40]}")
        with open(path, "rb") as fh:
            return fh.read()

    @server.prompt(title="Review my last session", description="How the most recent night (or a given one) went.")
    def review_session(night: Annotated[str, Field(description="YYYY-MM-DD; empty for the latest.")] = "") -> str:
        return (f"Review my imaging session of {night or 'the most recent night (list_sessions shows it)'} in fitsql. "
                "Summarize what was captured per target and filter, then use summarize_frames and the session "
                "comparison (sequence fields) to find when conditions or focus changed. Look at a contact sheet of the "
                "worst and best frames. Finish with what went well, what to fix next time, and which frames you would "
                "reject and why. Don't change any grades yet.")

    @server.prompt(title="Pick frames to reject", description="Find bad subs of a target before stacking.")
    def cull_frames(target: Annotated[str, Field(description="Target name.")],
                    filter: Annotated[str, Field(description="Optical filter; empty for all.")] = "") -> str:
        return (f"Help me cull my {target} light frames{f' in {filter}' if filter else ''} before stacking. Work through "
                "each filter and rig separately, because HFR and star counts don't compare across them. Look for "
                "outliers with summarize_frames(spread=true) and `where` expressions based on median and mad, and check "
                "clouds, trails, satellites and shadows. View borderline frames before judging. Then list what you would "
                "reject with the reason, how much integration remains per filter, and ask me before grading anything.")

    @server.prompt(title="Plan what to shoot next", description="Which targets and filters need more time.")
    def plan_imaging(goal: Annotated[str, Field(description="Anything to consider, e.g. moon phase or a target.")] = "") -> str:
        return ("Look through my targets in fitsql and suggest what to image next. Compare integration per filter within "
                "each target (list_targets(detail='hours')) to find unbalanced or unfinished projects, take into account which seasons and moon "
                "conditions I shot them in, and check whether calibration frames are missing (get_calibration_report). "
                f"Give me a short prioritized list with target hours per filter.{f' Also consider: {goal}' if goal else ''}")
