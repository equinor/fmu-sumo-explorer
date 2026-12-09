from __future__ import annotations

import math
import warnings
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, ClassVar
from uuid import UUID

import deprecation
import httpx

from fmu.sumo.explorer import objects
from fmu.sumo.explorer.cache import LRUCache
from fmu.sumo.explorer.standard_results import (
    IncompleteStandardResultQueryError,
    MultipleStandardResultsError,
    StandardResultError,
    StandardResultNotFoundError,
)

if TYPE_CHECKING:
    from fmu.datamodels.fmu_results import StandardResultIdentity
    from sumo.wrapper import SumoClient


# Type aliases
SelectArg = bool | str | dict[str, str | list[str]] | list[str]


def _gen_filter_none():
    def _fn(_):
        return None, None

    return _fn


def _gen_filter_id():
    """Match against document id(s) (in uuid format)."""

    def _fn(value):
        if value is None:
            return None, None
        else:
            return {
                "ids": {
                    "values": value if isinstance(value, list) else [value]
                }
            }, None

    return _fn


def _gen_filter_gen(attr):
    """Match property against either single value or list of values.
    If the value given is a boolean, tests for existence or not of the property.
    """

    def _fn(value):
        if value is None:
            return None, None
        elif value is True:
            return {"exists": {"field": attr}}, None
        elif value is False:
            return None, {"exists": {"field": attr}}
        elif isinstance(value, list):
            return {"terms": {attr: value}}, None
        else:
            return {"term": {attr: value}}, None

    return _fn


def _gen_filter_stage(attr):
    """Match property against either single value or list of values.
    If the value given is a boolean, tests for existence or not of the property.
    In addition, if the value is or includes "ensemble" expand to include it.
    """

    _inner = _gen_filter_gen(attr)

    def _fn(value):
        if value == "ensemble":
            return _inner(["ensemble"])
        elif isinstance(value, list) and set(value).intersection({"ensemble"}):
            return _inner(list(set(value).union({"ensemble"})))
        else:
            return _inner(value)

    return _fn


def _gen_filter_name():
    """Match against \"data.name\", or \"case.name\" for case objects."""

    def _fn(value):
        if value is None:
            return None, None
        else:
            return {
                "bool": {
                    "minimum_should_match": 1,
                    "should": [
                        {"term": {"data.name.keyword": value}},
                        {
                            "bool": {
                                "must": [
                                    {"term": {"class.keyword": "case"}},
                                    {"term": {"fmu.case.name.keyword": value}},
                                ]
                            }
                        },
                    ],
                }
            }, None

    return _fn


def _gen_filter_time():
    """Match against a TimeFilter instance."""

    def _fn(value):
        if value is None:
            return None, None
        else:
            return value._get_query(), None

    return _fn


def _gen_filter_bool(attr):
    """Match boolean value."""

    def _fn(value):
        if value is None:
            return None, None
        else:
            return {"term": {attr: value}}, None

    return _fn


def _gen_filter_complex():
    """Match against user-supplied query, which is a structured
    Elasticsearch query in dictionary form."""

    def _fn(value):
        if value is None:
            return None, None
        else:
            return value, None

    return _fn


_filterspec = {
    "id": [_gen_filter_id, None],
    "cls": [_gen_filter_gen, "class.keyword"],
    "time": [_gen_filter_time, None],
    "name": [_gen_filter_name, None],
    "uuid": [_gen_filter_gen, "fmu.case.uuid.keyword"],
    "relative_path": [_gen_filter_gen, "file.relative_path.keyword"],
    "tagname": [_gen_filter_gen, "data.tagname.keyword"],
    "dataformat": [_gen_filter_gen, "data.format.keyword"],
    "ensemble": [_gen_filter_gen, "fmu.ensemble.name.keyword"],
    "tag": [_gen_filter_gen, "tags.keyword"],
    "realization": [_gen_filter_gen, "fmu.realization.id"],
    "aggregation": [_gen_filter_gen, "fmu.aggregation.operation.keyword"],
    "stage": [_gen_filter_stage, "fmu.context.stage.keyword"],
    "column": [_gen_filter_gen, "data.spec.columns.keyword"],
    "vertical_domain": [_gen_filter_gen, "data.vertical_domain.keyword"],
    "content": [_gen_filter_gen, "data.content.keyword"],
    "status": [_gen_filter_gen, "_sumo.status.keyword"],
    "user": [_gen_filter_gen, "fmu.case.user.id.keyword"],
    "asset": [_gen_filter_gen, "access.asset.name.keyword"],
    "field": [_gen_filter_gen, "masterdata.smda.field.identifier.keyword"],
    "stratigraphic": [_gen_filter_bool, "data.stratigraphic"],
    "is_observation": [_gen_filter_bool, "data.is_observation"],
    "is_prediction": [_gen_filter_bool, "data.is_prediction"],
    "standard_result": [_gen_filter_gen, "data.standard_result.name.keyword"],
    "fluid_contact": [_gen_filter_gen, "data.fluid_contact.contact.keyword"],
    "property_attribute": [_gen_filter_gen, "data.property.attribute.keyword"],
    "geometry_name": [_gen_filter_gen, "data.geometry.name.keyword"],
    "entity": [_gen_filter_gen, "fmu.entity.uuid.keyword"],
    "affiliate": [_gen_filter_gen, "access.affiliate_roles.keyword"],
    "complex": [_gen_filter_complex, None],
    "has": [_gen_filter_none, None],
}


def _gen_filters(spec):
    res = {}
    for name, desc in spec.items():
        gen, param = desc
        if param is None:
            res[name] = gen()
        else:
            res[name] = gen(param)
    return res


filters = _gen_filters(_filterspec)

# Only single-valued identity/scope paths participate in strict uniqueness
# tracking; multivalued fields like ``column`` or ``tag`` remain unrestricted.
_TRACKED_SCALAR_PATHS: dict[str, str] = {
    "cls": "class",
    "uuid": "fmu.case.uuid",
    "ensemble": "fmu.ensemble.name",
    "realization": "fmu.realization.id",
    "aggregation": "fmu.aggregation.operation",
    "standard_result": "data.standard_result.name",
    "name": "data.name",
    "fluid_contact": "data.fluid_contact.contact",
    "property_attribute": "data.property.attribute",
    "geometry_name": "data.geometry.name",
}

_KWARG_FOR_PATH: dict[str, str] = {
    path: k for k, path in _TRACKED_SCALAR_PATHS.items()
}

_ES_FIELD_FOR_KWARG: dict[str, str] = {
    k: attr
    for k, (gen, attr) in _filterspec.items()
    if gen in (_gen_filter_gen, _gen_filter_stage, _gen_filter_bool)
    and attr is not None
} | {
    "name": "data.name.keyword",
    "t0": "data.time.t0.value",
    "t1": "data.time.t1.value",
}

_DATE_KWARGS: frozenset[str] = frozenset({"t0", "t1"})
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)


def _snapshot_filter_value(kwarg: str, value: Any) -> Any:
    """Snapshot mutable lists and canonicalize UUIDs for tracked filter inputs."""
    if kwarg not in _TRACKED_SCALAR_PATHS or value is None:
        return value
    if kwarg == "uuid":
        if isinstance(value, UUID):
            return str(value)
        if isinstance(value, list):
            return [str(v) if isinstance(v, UUID) else v for v in value]
    elif isinstance(value, list):
        return list(value)
    return value


def _normalize_scalar(kwarg: str, value: Any) -> Any | None:
    """Return a normalized scalar value for identity tracking, or None if non-scalar."""
    if isinstance(value, bool):
        return None
    if kwarg == "realization":
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isascii() and value.isdecimal():
            return int(value)
        return None
    if kwarg == "uuid" and isinstance(value, UUID):
        return str(value)
    if isinstance(value, str):
        return str(value)
    return None


@dataclass(frozen=True, slots=True)
class _IdentityFilterState:
    eq: dict[str, Any] = field(default_factory=dict)
    exists_paths: frozenset[str] = frozenset()
    absent_paths: frozenset[str] = frozenset()
    in_sets: dict[str, frozenset[Any]] = field(default_factory=dict)
    conflicts: frozenset[str] = frozenset()

    def updated(self, kwargs: dict[str, Any]) -> _IdentityFilterState:
        eq = dict(self.eq)
        exists = set(self.exists_paths)
        absent = set(self.absent_paths)
        in_sets = dict(self.in_sets)
        conflicts = set(self.conflicts)

        for k, v in kwargs.items():
            if k not in _TRACKED_SCALAR_PATHS or v is None:
                continue
            path = _TRACKED_SCALAR_PATHS[k]

            # _gen_filter_name only emits scalar term queries (no bool/list).
            if k == "name":
                norm = _normalize_scalar(k, v)
                if norm is not None:
                    if path in absent or (path in eq and eq[path] != norm):
                        conflicts.add(path)
                    else:
                        eq[path] = norm
                continue

            if v is True:
                if path in absent:
                    conflicts.add(path)
                exists.add(path)
            elif v is False:
                if path in eq or path in exists or path in in_sets:
                    conflicts.add(path)
                absent.add(path)
                eq.pop(path, None)
                exists.discard(path)
                in_sets.pop(path, None)
            elif isinstance(v, list):
                if len(v) == 0 or path in absent:
                    conflicts.add(path)
                    continue
                exists.add(path)
                norms = [_normalize_scalar(k, item) for item in v]
                if any(item is None for item in norms):
                    continue
                allowed = frozenset(norms)
                if path in in_sets:
                    allowed = in_sets[path] & allowed
                if not allowed or (path in eq and eq[path] not in allowed):
                    conflicts.add(path)
                elif len(allowed) == 1:
                    eq[path] = next(iter(allowed))
                    in_sets.pop(path, None)
                else:
                    in_sets[path] = allowed
            else:
                norm = _normalize_scalar(k, v)
                if norm is None:
                    continue
                if (
                    path in absent
                    or (path in in_sets and norm not in in_sets[path])
                    or (path in eq and eq[path] != norm)
                ):
                    conflicts.add(path)
                else:
                    eq[path] = norm

        return _IdentityFilterState(
            eq=eq,
            exists_paths=frozenset(exists),
            absent_paths=frozenset(absent),
            in_sets=in_sets,
            conflicts=frozenset(conflicts),
        )


def _format_es_timestamp_utc_ms(t: float) -> str:
    """Format epoch milliseconds in UTC, preserving sub-second precision."""
    dt = _EPOCH_UTC + timedelta(milliseconds=t)
    if dt.microsecond:
        return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def _build_bucket_query(query, field, size):
    return {
        "size": 0,
        "query": query,
        "aggs": {
            f"{field}": {
                "composite": {
                    "size": size,
                    "sources": [{f"{field}": {"terms": {"field": field}}}],
                }
            }
        },
    }


def _build_bucket_query_simple(query, field, size):
    return {
        "size": 0,
        "query": query,
        "aggs": {f"{field}": {"terms": {"field": field, "size": size}}},
    }


def _build_composite_query(query, fields, size):
    return {
        "size": 0,
        "query": query,
        "aggs": {
            "composite": {
                "composite": {
                    "size": size,
                    "sources": [
                        {k: {"terms": {"field": v}}} for k, v in fields.items()
                    ],
                }
            }
        },
    }


def _build_composite_buckets_query(query, sources, sub_aggs, size):
    composite_agg = {
        "composite": {
            "size": size,
            "sources": sources,
        }
    }
    if sub_aggs:
        composite_agg["aggs"] = sub_aggs
    return {
        "size": 0,
        "query": query,
        "aggs": {"composite": composite_agg},
    }


def _extract_buckets(bucketlist, field=None):
    if field is not None:
        return [
            (
                bucket["key"][field],
                bucket["doc_count"],
            )
            for bucket in bucketlist
        ]
    else:
        return [
            (
                bucket["key"],
                bucket["doc_count"],
            )
            for bucket in bucketlist
        ]


def _extract_composite_results(res):
    aggs = res["aggregations"]["composite"]
    after_key = aggs.get("after_key")
    buckets = [bucket["key"] for bucket in aggs["buckets"]]
    return buckets, after_key


def _extract_composite_buckets(res):
    aggs = res["aggregations"]["composite"]
    after_key = aggs.get("after_key")
    return aggs["buckets"], after_key


def _set_after_key(query, field, after_key):
    if after_key is not None:
        query["aggs"][field]["composite"]["after"] = after_key
    return query


def _set_search_after(query, after):
    if after is not None:
        query["search_after"] = after
    return query


def _es_timestamp_utc(t):
    return (
        datetime.fromtimestamp(int(t / 1000))
        .astimezone(timezone(timedelta(), "UTC"))
        .isoformat()
        .replace("+00:00", "Z")
    )


class Pit:
    def __init__(self, sumo: SumoClient, keepalive="5m"):
        self._sumo = sumo
        self._keepalive = keepalive
        self._id = None

    def __enter__(self):
        res = self._sumo.post("/pit", params={"keep-alive": self._keepalive})
        self._id = res.json()["id"]
        return self

    def __exit__(self, *_):
        if self._id is not None:
            self._sumo.delete("/pit", params={"id": self._id})
        return False

    async def __aenter__(self):
        res = await self._sumo.post_async(
            "/pit", params={"keep-alive": self._keepalive}
        )
        self._id = res.json()["id"]
        return self

    async def __aexit__(self, *_):
        if self._id is not None:
            await self._sumo.delete_async("/pit", params={"id": self._id})
        return False

    def stamp_query(self, query):
        query["pit"] = {"id": self._id, "keep_alive": self._keepalive}
        return query

    def update_from_result(self, result):
        self._id = result["pit_id"]


class SearchContext:
    def __init__(
        self,
        sumo: SumoClient,
        must: list | None = None,
        must_not: list | None = None,
        hidden=False,
        visible=True,
        eq: dict[str, Any] | None = None,
        _id_state: _IdentityFilterState | None = None,
    ):
        self._sumo = sumo
        self._must = must[:] if must is not None else []
        self._must_not = must_not[:] if must_not is not None else []
        self._visible = visible
        self._hidden = hidden
        if _id_state is not None:
            self._id_state = _id_state
        elif eq is not None:
            self._id_state = _IdentityFilterState(eq=dict(eq))
        else:
            self._id_state = _IdentityFilterState()
        self._field_values = {}
        self._field_values_and_counts = {}
        self._hits = None
        self._cache = LRUCache(capacity=200)
        self._length = None
        self._select: SelectArg = {
            "excludes": ["fmu.realization.parameters"],
        }
        self._sort = {"_doc": {"order": "asc"}}
        self._limit = None

    def __str__(self):
        cls = self.__class__.__name__
        length = len(self)
        if length == 0:
            return f"<{cls}: {length} objects>"
        else:
            if len(self.classes) == 1:
                return f"<{cls}: {length} objects of type {self.classes[0]}>"
            else:
                return f"<{cls}: {length} objects of types {self.classes}>"

    def __repr__(self):
        return self.__str__()

    @property
    def _query(self):
        must = self._must[:]
        must_not = self._must_not[:]
        if self._visible and not self._hidden:
            must_not.append({"term": {"_sumo.hidden": True}})
        elif not self._visible and self._hidden:
            must.append({"term": {"_sumo.hidden": True}})
        if len(must_not) == 0:
            if len(must) == 1:
                return must[0]
            else:
                return {"bool": {"filter": must}}
        else:
            if len(must) == 0:
                return {"bool": {"must_not": must_not}}
            else:
                return {"bool": {"filter": must, "must_not": must_not}}

    def _to_sumo(self, obj, blob=None) -> objects.Document:
        cls = obj["_source"]["class"]
        if cls == "case":
            return objects.Case(self._sumo, obj)
        # ELSE
        constructor = {
            "cube": objects.Cube,
            "dictionary": objects.Dictionary,
            "polygons": objects.Polygons,
            "surface": objects.Surface,
            "table": objects.Table,
            "cpgrid": objects.CPGrid,
            "cpgrid_property": objects.CPGridProperty,
            "ensemble": objects.Ensemble,
            "realization": objects.Realization,
        }.get(cls)
        if constructor is None:
            warnings.warn(f"No constructor for class {cls}")
            constructor = objects.Child
        return constructor(self._sumo, obj, blob)

    def __len__(self):
        if self._hits is not None:
            return len(self._hits)
        if self._length is None:
            query = {"query": self._query}
            res = self._sumo.post("/count", json=query).json()
            self._length = res["count"]
            if self._limit is not None:
                self._length = min(self._length, self._limit)
        return self._length

    async def length_async(self):
        if self._hits is not None:
            return len(self._hits)
        if self._length is None:
            query = {"query": self._query}
            res = (await self._sumo.post_async("/count", json=query)).json()
            self._length = res["count"]
            if self._limit is not None:
                self._length = min(self._length, self._limit)
        return self._length

    def __search_all(self, query, size: int = 1000, select: SelectArg = False):
        tot_count = len(self)
        query = {
            "query": query,
            "size": size,
            "_source": select,
            "sort": self._sort,
            "track_total_hits": True,
        }
        if tot_count <= size:
            # fast path: try searching without Pit
            query["size"] = tot_count
            res = self._sumo.post("/search", json=query).json()
            hits = res["hits"]["hits"]
            if select is False:
                return [hit["_id"] for hit in hits]
            else:
                return hits
        # ELSE
        all_hits = []
        after = None
        with Pit(self._sumo, "1m") as pit:
            while len(all_hits) < tot_count:
                query = pit.stamp_query(_set_search_after(query, after))
                query["size"] = min(size, tot_count - len(all_hits))
                res = self._sumo.post("/search", json=query).json()
                pit.update_from_result(res)
                hits = res["hits"]["hits"]
                if len(hits) == 0:
                    break
                after = hits[-1]["sort"]
                if select is False:
                    all_hits.extend([hit["_id"] for hit in hits])
                else:
                    all_hits.extend(hits)
        return all_hits

    def _search_all(self, select: SelectArg = False):
        return self.__search_all(query=self._query, size=1000, select=select)

    async def __search_all_async(
        self, query, size: int = 1000, select: SelectArg = False
    ):
        tot_count = await self.length_async()
        query = {
            "query": query,
            "size": size,
            "_source": select,
            "sort": self._sort,
            "track_total_hits": True,
        }
        if tot_count <= size:
            # fast path: try searching without Pit
            query["size"] = tot_count
            res = (await self._sumo.post_async("/search", json=query)).json()
            hits = res["hits"]["hits"]
            if select is False:
                return [hit["_id"] for hit in hits]
            else:
                return hits
        # ELSE
        all_hits = []
        after = None
        async with Pit(self._sumo, "1m") as pit:
            while len(all_hits) < tot_count:
                query = pit.stamp_query(_set_search_after(query, after))
                query["size"] = min(size, tot_count - len(all_hits))
                res = (
                    await self._sumo.post_async("/search", json=query)
                ).json()
                pit.update_from_result(res)
                hits = res["hits"]["hits"]
                if len(hits) == 0:
                    break
                after = hits[-1]["sort"]
                if select is False:
                    all_hits.extend([hit["_id"] for hit in hits])
                else:
                    all_hits.extend(hits)
        return all_hits

    async def _search_all_async(self, select: SelectArg = False):
        return await self.__search_all_async(
            query=self._query, size=1000, select=select
        )

    def _getuuids(self):
        return self._search_all()

    async def _getuuids_async(self):
        return await self._search_all_async()

    @property
    def uuids(self):
        if self._hits is None:
            self._hits = self._getuuids()
        return self._hits

    @property
    async def uuids_async(self):
        if self._hits is None:
            self._hits = await self._getuuids_async()
        return self._hits

    def __iter__(self):
        self._curr_index = 0
        return self

    def __next__(self):
        if self._hits is None:
            self._hits = self._search_all()
        if self._curr_index < len(self._hits):
            uuid = self._hits[self._curr_index]
            self._maybe_prefetch(self._curr_index)
            self._curr_index += 1
            return self.get_object(uuid)
        else:
            raise StopIteration

    def __aiter__(self):
        self._curr_index = 0
        return self

    async def __anext__(self):
        if self._hits is None:
            self._hits = await self._search_all_async()
        if self._curr_index < len(self._hits):
            uuid = self._hits[self._curr_index]
            await self._maybe_prefetch_async(self._curr_index)
            self._curr_index += 1
            return await self.get_object_async(uuid)
        else:
            raise StopAsyncIteration

    def __getitem__(self, index):
        if self._hits is None:
            self._hits = self._getuuids()
        self._maybe_prefetch(index)
        uuid = self._hits[index]
        return self.get_object(uuid)

    async def getitem_async(self, index):
        if self._hits is None:
            self._hits = await self._getuuids_async()
        await self._maybe_prefetch_async(index)
        uuid = self._hits[index]
        return await self.get_object_async(uuid)

    @property
    def single(self):
        """Verifies that SearchContext contains exactly one object,
        and returns it.
        """
        assert len(self) == 1
        return self[0]

    @property
    async def single_async(self):
        """Verifies that SearchContext contains exactly one object,
        and returns it.
        """
        assert await self.length_async() == 1
        return await self.getitem_async(0)

    def select(self, sel) -> SearchContext:
        """Specify what should be returned from elasticsearch.
        Has the side effect of clearing the lru cache.
        sel is either a single string value, a list of string value,
        or a dictionary with keys "includes" and/or "excludes" and
        the values are lists of strings. The string values are nested
        property names.

        This method returns itself, so it is chainable, but the select
        settings will not propagate into a new SearchContext
        (specifically, it will not be passed into the result of .filter()).

        Args:
            sel (str | List(str) | Dict(str, List[str]): select specification
        Returns:
            SearchContext (itself)
        """

        required = {"class"}

        def extreq(lst):
            if isinstance(lst, str):
                lst = [lst]
            return list(set(lst) | required)

        if isinstance(sel, str):
            self._select = extreq([sel])
        elif isinstance(sel, list):
            self._select = extreq(sel)
        elif isinstance(sel, dict):
            inc = sel.get("includes")
            exc = sel.get("excludes")
            slct = {}
            if inc is not None:
                slct["includes"] = extreq(inc)
            if exc is not None:
                slct["excludes"] = exc
            self._select = slct
        self._cache.clear()
        return self

    def sort(self, sortspec):
        """Set sort order.

        Args: sortspec: A single sort specification, or a list of sort
          specifications, each of which is a an object with a field as
          key and a dictionary with key "order" and "asc" or "desc" as
          value.  The default is {"_doc": {"order": "asc"}}

          This method returns itself, so it is chainable, but the sort
          settings will not propagate into a new SearchContextBase
          (specifically, it will not be passed into the result of .filter()).

        Returns: SearchContext (itself)

        """
        self._sort = sortspec
        self._hits = None
        return self

    def limit(self, n=None):
        """Set max number of items to search. If set to None, there is no limit.
        Args:
          n: Optional[int]

        This method returns itself, so it is chainable, but the sort
        settings will not propagate into a new SearchContextBase
        (specifically, it will not be passed into the result of .filter()).

        Returns: SearchContext (itself)
        """
        self._limit = n
        self._length = None
        self._hits = None
        return self

    def get_object(self, uuid: str) -> objects.Document:
        """Get metadata object by uuid

        Args:
            uuid (str): uuid of metadata object
            select (List[str]): list of metadata fields to return

        Returns:
            Dict: a metadata object
        """
        obj = self._cache.get(uuid)
        if obj is None:
            obj = self._sumo.get(f"/objects('{uuid}')").json()
            self._cache.put(uuid, obj)

        return self._to_sumo(obj)

    async def get_object_async(self, uuid: str) -> objects.Document:
        """Get metadata object by uuid

        Args:
            uuid (str): uuid of metadata object
            select (List[str]): list of metadata fields to return

        Returns:
            Dict: a metadata object
        """

        obj = self._cache.get(uuid)
        if obj is None:
            obj = (await self._sumo.get_async(f"/objects('{uuid}')")).json()
            self._cache.put(uuid, obj)

        return self._to_sumo(obj)

    def _maybe_prefetch(self, index):
        assert isinstance(self._hits, list)
        uuid = self._hits[index]
        if self._cache.has(uuid):
            return
        uuids = self._hits[index : min(index + 100, len(self._hits))]
        uuids = [uuid for uuid in uuids if not self._cache.has(uuid)]
        hits = self.__search_all(
            {"ids": {"values": uuids}},
            select=self._select,
        )
        if len(hits) == 0:
            return
        for hit in hits:
            self._cache.put(hit["_id"], hit)
        return

    async def _maybe_prefetch_async(self, index):
        assert isinstance(self._hits, list)
        uuid = self._hits[index]
        if self._cache.has(uuid):
            return
        uuids = self._hits[index : min(index + 100, len(self._hits))]
        uuids = [uuid for uuid in uuids if not self._cache.has(uuid)]
        hits = await self.__search_all_async(
            {"ids": {"values": uuids}},
            select=self._select,
        )
        if len(hits) == 0:
            return
        for hit in hits:
            self._cache.put(hit["_id"], hit)
        return

    def get_objects(
        self,
        uuids: list[str],
        select: SelectArg,
    ) -> list[dict]:
        size = (
            1000
            if select is False
            else 100
            if isinstance(select, (list, dict))
            else 10
        )
        return self.__search_all(
            {"ids": {"values": uuids}}, size=size, select=select
        )

    async def get_objects_async(
        self, uuids: list[str], select: SelectArg
    ) -> list[dict]:
        size = (
            1000
            if select is False
            else 100
            if isinstance(select, (list, dict))
            else 10
        )
        return await self.__search_all_async(
            {"ids": {"values": uuids}}, size=size, select=select
        )

    def _get_buckets(
        self,
        field: str,
    ) -> list[dict]:
        """Get a List of buckets

        Arguments:
            - field (str): a field in the metadata

        Returns:
            A List of unique values for a given field
        """

        buckets_per_batch = 10000

        # fast path: try without Pit
        query = _build_bucket_query_simple(
            self._query, field, buckets_per_batch
        )
        res = self._sumo.post("/search", json=query).json()
        other_docs_count = res["aggregations"][field]["sum_other_doc_count"]
        if other_docs_count == 0:
            buckets = _extract_buckets(res["aggregations"][field]["buckets"])
            return buckets

        query = _build_bucket_query(self._query, field, buckets_per_batch)
        all_buckets = []
        after_key = None
        with Pit(self._sumo, "1m") as pit:
            while True:
                query = pit.stamp_query(
                    _set_after_key(query, field, after_key)
                )
                res = self._sumo.post("/search", json=query).json()
                pit.update_from_result(res)
                buckets = _extract_buckets(
                    res["aggregations"][field]["buckets"], field
                )
                if len(buckets) == 0:
                    break
                after_key = res["aggregations"][field]["after_key"]
                all_buckets.extend(buckets)
                if len(buckets) < buckets_per_batch:
                    break

        return all_buckets

    def _get_buckets_partitioned(self, field: str) -> list[dict]:
        buckets_per_partition = 10000
        nvals = self.metrics.cardinality(field)
        num_partitions = math.ceil(nvals / buckets_per_partition)
        all_buckets = []
        with Pit(self._sumo, "1m") as pit:
            for p in range(num_partitions):
                qdoc = {
                    "query": self._query,
                    "size": 0,
                    "aggs": {
                        "values": {
                            "terms": {
                                "field": field,
                                "include": {
                                    "partition": p,
                                    "num_partitions": num_partitions,
                                },
                                "size": buckets_per_partition,
                            }
                        }
                    },
                }
                qdoc = pit.stamp_query(qdoc)
                res = self._sumo.post("/search", json=qdoc).json()
                buckets = _extract_buckets(
                    res["aggregations"]["values"]["buckets"]
                )
                all_buckets.extend(buckets)

        return sorted(all_buckets, key=lambda b: b[1])

    async def _get_buckets_async(
        self,
        field: str,
    ) -> list[dict]:
        """Get a List of buckets

        Arguments:
            - field (str): a field in the metadata

        Returns:
            A List of unique values for a given field
        """

        buckets_per_batch = 10000

        # fast path: try without Pit
        query = _build_bucket_query_simple(
            self._query, field, buckets_per_batch
        )
        res = (await self._sumo.post_async("/search", json=query)).json()
        other_docs_count = res["aggregations"][field]["sum_other_doc_count"]
        if other_docs_count == 0:
            buckets = _extract_buckets(res["aggregations"][field]["buckets"])
            return buckets

        query = _build_bucket_query(self._query, field, buckets_per_batch)
        all_buckets = []
        after_key = None
        async with Pit(self._sumo, "1m") as pit:
            while True:
                query = pit.stamp_query(
                    _set_after_key(query, field, after_key)
                )
                res = await self._sumo.post_async("/search", json=query)
                res = res.json()
                pit.update_from_result(res)
                buckets = _extract_buckets(
                    res["aggregations"][field]["buckets"], field
                )
                if len(buckets) == 0:
                    break
                after_key = res["aggregations"][field]["after_key"]
                all_buckets.extend(buckets)
                if len(buckets) < buckets_per_batch:
                    break

        return all_buckets

    async def _get_buckets_partitioned_async(self, field: str) -> list[dict]:
        buckets_per_partition = 10000
        nvals = await self.metrics.cardinality_async(field)
        num_partitions = math.ceil(nvals / buckets_per_partition)
        all_buckets = []
        async with Pit(self._sumo, "1m") as pit:
            for p in range(num_partitions):
                qdoc = {
                    "query": self._query,
                    "size": 0,
                    "aggs": {
                        "values": {
                            "terms": {
                                "field": field,
                                "include": {
                                    "partition": p,
                                    "num_partitions": num_partitions,
                                },
                                "size": buckets_per_partition,
                            }
                        }
                    },
                }
                qdoc = pit.stamp_query(qdoc)
                res = (
                    await self._sumo.post_async("/search", json=qdoc)
                ).json()
                buckets = _extract_buckets(
                    res["aggregations"]["values"]["buckets"]
                )
                all_buckets.extend(buckets)

        return sorted(all_buckets, key=lambda b: b[1])

    def get_field_values_and_counts(self, field: str) -> dict[str, int]:
        """Get List of unique values with occurrence counts for a given field

        Arguments:
            - field (str): a metadata field

        Returns:
            A mapping from unique values to count.
        """
        if field not in self._field_values_and_counts:
            buckets = {
                b[0]: b[1] for b in self._get_buckets_partitioned(field)
            }
            self._field_values_and_counts[field] = buckets

        return self._field_values_and_counts[field]

    def get_field_values(self, field: str) -> list:
        """Get List of unique values for a given field

        Arguments:
            - field (str): a metadata field

        Returns:
            A List of unique values for the given field
        """
        if field not in self._field_values:
            buckets = self._get_buckets_partitioned(field)
            self._field_values[field] = [bucket[0] for bucket in buckets]

        return self._field_values[field]

    @deprecation.deprecated(
        details="Use the method 'get_field_values' instead."
    )
    def _get_field_values(self, field: str) -> list:
        """Get List of unique values for a given field

        Arguments:
            - field (str): a metadata field

        Returns:
            A List of unique values for the given field
        """
        return self.get_field_values(field)

    def match_field_values(self, field: str, patterns: list[str]) -> list[str]:
        query = {
            "query": self._query,
            "size": 0,
            "aggs": {
                "values": {
                    "terms": {
                        "field": field,
                        "include": "|".join(patterns),
                        "size": 1000,
                    }
                }
            },
        }
        res = self._sumo.post("/search", json=query).json()
        return [
            bucket["key"]
            for bucket in res["aggregations"]["values"]["buckets"]
        ]

    async def get_field_values_and_counts_async(
        self, field: str
    ) -> dict[str, int]:
        """Get List of unique values with occurrence counts for a given field

        Arguments:
            - field (str): a metadata field

        Returns:
            A mapping from unique values to count.
        """
        if field not in self._field_values_and_counts:
            buckets = {
                b[0]: b[1]
                for b in await self._get_buckets_partitioned_async(field)
            }
            self._field_values_and_counts[field] = buckets

        return self._field_values_and_counts[field]

    async def get_field_values_async(self, field: str) -> list:
        """Get List of unique values for a given field

        Arguments:
            - field (str): a metadata field

        Returns:
            A List of unique values for the given field
        """
        if field not in self._field_values:
            buckets = await self._get_buckets_partitioned_async(field)
            self._field_values[field] = [bucket[0] for bucket in buckets]

        return self._field_values[field]

    @deprecation.deprecated(
        details="Use the method 'get_field_values' instead."
    )
    async def _get_field_values_async(self, field: str) -> list:
        """Get List of unique values for a given field

        Arguments:
            - field (str): a metadata field

        Returns:
            A List of unique values for the given field
        """
        return await self.get_field_values_async(field)

    async def match_field_values_async(
        self, field: str, patterns: list[str]
    ) -> list[str]:
        query = {
            "query": self._query,
            "size": 0,
            "aggs": {
                "values": {
                    "terms": {
                        "field": field,
                        "include": "|".join(patterns),
                        "size": 1000,
                    }
                }
            },
        }
        res = (await self._sumo.post_async("/search", json=query)).json()
        return [
            bucket["key"]
            for bucket in res["aggregations"]["values"]["buckets"]
        ]

    _timestamp_query: ClassVar = {
        "bool": {
            "must": [{"exists": {"field": "data.time.t0"}}],
            "must_not": [{"exists": {"field": "data.time.t1"}}],
        }
    }

    def get_composite_agg(self, fields: dict[str, str]):
        buckets_per_batch = 1000
        query = _build_composite_query(self._query, fields, buckets_per_batch)
        all_buckets = []
        after_key = None
        with Pit(self._sumo, "1m") as pit:
            while True:
                query = pit.stamp_query(
                    _set_after_key(query, "composite", after_key)
                )
                res = self._sumo.post("/search", json=query)
                res = res.json()
                pit.update_from_result(res)
                buckets, after_key = _extract_composite_results(res)
                if len(buckets) == 0:
                    break
                all_buckets = all_buckets + buckets
                if len(buckets) < buckets_per_batch:
                    break

        return all_buckets

    async def get_composite_agg_async(self, fields: dict[str, str]):
        buckets_per_batch = 1000
        query = _build_composite_query(self._query, fields, buckets_per_batch)
        all_buckets = []
        after_key = None
        async with Pit(self._sumo, "1m") as pit:
            while True:
                query = pit.stamp_query(
                    _set_after_key(query, "composite", after_key)
                )
                res = await self._sumo.post_async("/search", json=query)
                res = res.json()
                pit.update_from_result(res)
                buckets, after_key = _extract_composite_results(res)
                if len(buckets) == 0:
                    break
                all_buckets = all_buckets + buckets
                if len(buckets) < buckets_per_batch:
                    break

        return all_buckets

    def get_composite_buckets(
        self,
        sources: list[dict[str, Any]],
        sub_aggs: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Paginated composite aggregation returning the full buckets.

        Unlike `get_composite_agg`, which returns only the composite keys, this returns the
        complete bucket dictionaries (including `doc_count` and any sub-aggregation results), and
        accepts raw Elasticsearch composite sources as well as optional metric sub-aggregations.

        Arguments:
            - sources: raw Elasticsearch composite sources, e.g.
                [{"name": {"terms": {"field": "data.name.keyword"}}},
                 {"t0": {"terms": {"field": "data.time.t0.value", "missing_bucket": True}}}]
            - sub_aggs: optional sub-aggregations applied within each bucket, e.g.
                {"value_min": {"min": {"field": "data.spec.value_statistics.min"}}}

        Returns:
            A list of bucket dictionaries, each with "key", "doc_count" and any sub-aggregation
            results.
        """
        buckets_per_batch = 1000
        query = _build_composite_buckets_query(
            self._query, sources, sub_aggs, buckets_per_batch
        )
        all_buckets: list[dict[str, Any]] = []
        after_key = None
        with Pit(self._sumo, "1m") as pit:
            while True:
                query = pit.stamp_query(
                    _set_after_key(query, "composite", after_key)
                )
                res = self._sumo.post("/search", json=query)
                res = res.json()
                pit.update_from_result(res)
                buckets, after_key = _extract_composite_buckets(res)
                if len(buckets) == 0:
                    break
                all_buckets = all_buckets + buckets
                if len(buckets) < buckets_per_batch:
                    break

        return all_buckets

    async def get_composite_buckets_async(
        self,
        sources: list[dict[str, Any]],
        sub_aggs: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Paginated composite aggregation returning the full buckets.

        Unlike `get_composite_agg_async`, which returns only the composite keys, this returns the
        complete bucket dictionaries (including `doc_count` and any sub-aggregation results), and
        accepts raw Elasticsearch composite sources as well as optional metric sub-aggregations.

        Arguments:
            - sources: raw Elasticsearch composite sources, e.g.
                [{"name": {"terms": {"field": "data.name.keyword"}}},
                 {"t0": {"terms": {"field": "data.time.t0.value", "missing_bucket": True}}}]
            - sub_aggs: optional sub-aggregations applied within each bucket, e.g.
                {"value_min": {"min": {"field": "data.spec.value_statistics.min"}}}

        Returns:
            A list of bucket dictionaries, each with "key", "doc_count" and any sub-aggregation
            results.
        """
        buckets_per_batch = 1000
        query = _build_composite_buckets_query(
            self._query, sources, sub_aggs, buckets_per_batch
        )
        all_buckets: list[dict[str, Any]] = []
        after_key = None
        async with Pit(self._sumo, "1m") as pit:
            while True:
                query = pit.stamp_query(
                    _set_after_key(query, "composite", after_key)
                )
                res = await self._sumo.post_async("/search", json=query)
                res = res.json()
                pit.update_from_result(res)
                buckets, after_key = _extract_composite_buckets(res)
                if len(buckets) == 0:
                    break
                all_buckets = all_buckets + buckets
                if len(buckets) < buckets_per_batch:
                    break

        return all_buckets

    def _context_for_class(self, cls):
        return self.filter(cls=cls)

    @property
    def hidden(self):
        return SearchContext(
            sumo=self._sumo,
            must=self._must,
            must_not=self._must_not,
            hidden=True,
            visible=False,
            _id_state=self._id_state,
        )

    @property
    def visible(self):
        return SearchContext(
            sumo=self._sumo,
            must=self._must,
            must_not=self._must_not,
            hidden=False,
            visible=True,
            _id_state=self._id_state,
        )

    @property
    def all(self):
        return SearchContext(
            sumo=self._sumo,
            must=self._must,
            must_not=self._must_not,
            hidden=True,
            visible=True,
            _id_state=self._id_state,
        )

    @property
    def cases(self):
        """Cases from current selection."""
        uuids = self.get_field_values("fmu.case.uuid.keyword")
        return objects.Cases(self, uuids)

    @property
    async def cases_async(self):
        """Cases from current selection."""
        uuids = await self.get_field_values_async("fmu.case.uuid.keyword")
        return objects.Cases(self, uuids)

    @property
    def ensembles(self):
        """Ensembles from current selection."""
        uuids = self.get_field_values("fmu.ensemble.uuid.keyword")
        return objects.Ensembles(self, uuids)

    @property
    async def ensembles_async(self):
        """Ensembles from current selection."""
        uuids = await self.get_field_values_async("fmu.ensemble.uuid.keyword")
        return objects.Ensembles(self, uuids)

    @property
    def realizations(self):
        """Realizations from current selection."""
        uuids = self.get_field_values("fmu.realization.uuid.keyword")
        return objects.Realizations(self, uuids)

    @property
    async def realizations_async(self):
        """Realizations from current selection."""
        uuids = await self.get_field_values_async(
            "fmu.realization.uuid.keyword"
        )
        return objects.Realizations(self, uuids)

    @property
    def reference_realizations(self):
        """Reference realizations from current selection."""
        return self.filter(
            cls="realization",
            complex={"term": {"fmu.realization.is_reference": True}},
        )

    @property
    async def reference_realizations_async(self):
        """Reference realizations from current selection."""
        return self.filter(
            cls="realization",
            complex={"term": {"fmu.realization.is_reference": True}},
        )

    @property
    def template_paths(self) -> list[str]:
        return {obj.template_path for obj in self}

    @property
    def metrics(self):
        """Metrics for current search context."""
        return objects.Metrics(self)

    @property
    def timestamps(self) -> list[str]:
        """List of unique timestamps in SearchContext"""
        ts = self.filter(complex=self._timestamp_query).get_field_values(
            "data.time.t0.value"
        )
        return [_es_timestamp_utc(t) for t in ts]

    @property
    async def timestamps_async(self) -> list[str]:
        """List of unique timestamps in SearchContext"""
        ts = await self.filter(
            complex=self._timestamp_query
        ).get_field_values_async("data.time.t0.value")
        return [_es_timestamp_utc(t) for t in ts]

    def _extract_intervals(self, res):
        buckets = res.json()["aggregations"]["t0"]["buckets"]
        intervals = []

        for bucket in buckets:
            t0 = bucket["key_as_string"]

            for t1 in bucket["t1"]["buckets"]:
                intervals.append((t0, t1["key_as_string"]))

        return intervals

    _intervals_aggs: ClassVar = {
        "t0": {
            "terms": {"field": "data.time.t0.value", "size": 50},
            "aggs": {
                "t1": {
                    "terms": {
                        "field": "data.time.t1.value",
                        "size": 50,
                    }
                }
            },
        }
    }

    @property
    def intervals(self) -> list[tuple]:
        """List of unique intervals in SearchContext"""
        res = self._sumo.post(
            "/search",
            json={
                "query": self._query,
                "size": 0,
                "aggs": self._intervals_aggs,
            },
        )

        return self._extract_intervals(res)

    @property
    async def intervals_async(self) -> list[tuple]:
        """List of unique intervals in SearchContext"""
        res = await self._sumo.post_async(
            "/search",
            json={
                "query": self._query,
                "size": 0,
                "aggs": self._intervals_aggs,
            },
        )

        return self._extract_intervals(res)

    def filter(self, **kwargs) -> SearchContext:
        """Filter SearchContext"""

        snapshotted = {
            k: _snapshot_filter_value(k, v) for k, v in kwargs.items()
        }
        must = self._must[:]
        must_not = self._must_not[:]
        for k, v in snapshotted.items():
            f = filters.get(k)
            if f is None:
                raise ValueError(f"Don't know how to generate filter for {k}")
            _must, _must_not = f(v)
            if _must:
                must.append(_must)
            if _must_not is not None:
                must_not.append(_must_not)

        sc = SearchContext(
            self._sumo,
            must=must,
            must_not=must_not,
            hidden=self._hidden,
            visible=self._visible,
            _id_state=self._id_state.updated(snapshotted),
        )

        if "has" in kwargs:
            # Get list of cases matched by current filter set
            uuids = sc.get_field_values("fmu.case.uuid.keyword")
            # Generate new searchcontext for objects that match the uuids
            # and also satisfy the "has" filter
            sc = SearchContext(
                self._sumo,
                must=[
                    {"terms": {"fmu.case.uuid.keyword": uuids}},
                    kwargs["has"],
                ],
            )
            uuids = sc.get_field_values("fmu.case.uuid.keyword")
            sc = SearchContext(
                self._sumo,
                must=[{"ids": {"values": uuids}}],
            )

        return sc

    @staticmethod
    def _kwarg_for_identity_path(path: str) -> str:
        kwarg = _KWARG_FOR_PATH.get(path)
        if kwarg is None:
            raise StandardResultError(
                f"Unsupported identity path {path!r} in this version of fmu-sumo."
            )
        return kwarg

    def _resolve_standard_result_identities(
        self, *, require_single_variant: bool
    ) -> tuple[str, list[StandardResultIdentity]]:
        from fmu.datamodels.fmu_results import get_standard_result_identities

        state = self._id_state
        if state.conflicts:
            conflict_desc = ", ".join(
                f"{p} (filter '{_KWARG_FOR_PATH.get(p, p)}')"
                for p in sorted(state.conflicts)
            )
            raise StandardResultError(
                f"Conflicting filter values for: {conflict_desc}."
            )

        name = state.eq.get("data.standard_result.name")
        if name is None:
            raise StandardResultError(
                "No single standard_result filter set. "
                "Narrow with .filter(standard_result='<name>') first."
            )

        try:
            identities = get_standard_result_identities(name)
        except ValueError as err:
            raise StandardResultError(
                f"Unknown standard result {name!r}."
            ) from err

        if not identities:
            raise StandardResultError(
                f"Strict identity is not yet defined for standard result {name!r}."
            )

        if "class" in state.absent_paths:
            raise StandardResultError(
                f"Filter 'cls=False' is incompatible with standard result {name!r}."
            )

        cls_filter = state.eq.get("class")
        cls_allowed = state.in_sets.get("class")
        candidates = [
            identity
            for identity in identities
            if (
                cls_filter is None or identity.object_class.value == cls_filter
            )
            and (
                cls_allowed is None
                or identity.object_class.value in cls_allowed
            )
        ]
        if not candidates:
            expected = [i.object_class.value for i in identities]
            actual = (
                cls_filter
                if cls_filter is not None
                else sorted(cls_allowed or ())
            )
            raise StandardResultError(
                f"Class filter {actual!r} does not match standard result "
                f"{name!r} (expected one of {expected})."
            )
        if require_single_variant and len(candidates) > 1:
            classes = [i.object_class.value for i in candidates]
            raise IncompleteStandardResultQueryError(
                f"Standard result {name!r} spans multiple classes ({classes}); "
                "narrow with .filter(cls=...) or e.g. .grids / .grid_properties."
            )

        for identity in candidates:
            for required in identity.paths:
                if required in state.absent_paths:
                    kwarg = _KWARG_FOR_PATH.get(required, required)
                    raise StandardResultError(
                        f"Filter '{kwarg}=False' ({required}) is incompatible "
                        f"with standard result {name!r}."
                    )
            for excluded in identity.excluded_paths:
                if (
                    excluded in state.eq
                    or excluded in state.exists_paths
                    or excluded in state.in_sets
                ):
                    kwarg = _KWARG_FOR_PATH.get(excluded, excluded)
                    raise StandardResultError(
                        f"Context or filter on '{kwarg}' ({excluded}) is "
                        f"incompatible with standard result {name!r} "
                        f"(scope={identity.scope.value})."
                    )

        return str(name), candidates

    def _context_for_identity(
        self, identity: StandardResultIdentity
    ) -> SearchContext:
        if self._id_state.eq.get("class") == identity.object_class.value:
            sc = self
        else:
            sc = self.filter(cls=identity.object_class.value)
        must_not = sc._must_not + [
            {"exists": {"field": path}} for path in identity.excluded_paths
        ]
        return SearchContext(
            sc._sumo,
            must=sc._must,
            must_not=must_not,
            hidden=sc._hidden,
            visible=sc._visible,
            _id_state=sc._id_state,
        )

    def _prepare_single_standard_result(
        self,
    ) -> tuple[SearchContext, dict[str, Any]]:
        name, candidates = self._resolve_standard_result_identities(
            require_single_variant=True
        )
        identity = candidates[0]
        state = self._id_state
        missing: list[str] = []
        searched: dict[str, Any] = {
            "standard_result": name,
            "cls": identity.object_class.value,
        }
        for path in identity.paths:
            kwarg = self._kwarg_for_identity_path(path)
            if path in state.eq:
                searched[kwarg] = state.eq[path]
            else:
                missing.append(f"{path} (filter '{kwarg}')")
        if missing:
            hint = ", ".join(missing)
            raise IncompleteStandardResultQueryError(
                f"Standard result is not uniquely specified; missing: {hint}."
            )
        return self._context_for_identity(identity), searched

    def _handle_single_standard_result_response(
        self, res: dict[str, Any], searched: dict[str, Any]
    ) -> objects.Document:
        hits_block = res["hits"]
        total_raw = hits_block["total"]
        total = (
            total_raw["value"] if isinstance(total_raw, dict) else total_raw
        )
        hits = hits_block["hits"]
        if total == 0 or len(hits) == 0:
            raise StandardResultNotFoundError(
                f"No document found matching standard result identity {searched}."
            )
        if total > 1 or len(hits) > 1:
            ids = [hit["_id"] for hit in hits]
            raise MultipleStandardResultsError(
                f"Expected 1 document for standard result identity {searched}, "
                f"found {total} (sample IDs: {ids})."
            )
        return self._to_sumo(hits[0])

    @property
    def single_standard_result(self) -> objects.Document:
        """Validate uniqueness filters for the active standard result and return its single document.

        Note: Raw ``complex=`` filters are opaque to preflight validation.

        Raises:
            IncompleteStandardResultQueryError: If required identity filters are missing.
            StandardResultNotFoundError: If no matching document exists.
            MultipleStandardResultsError: If more than one document matches.
            StandardResultError: If filters are conflicting or unsupported.
        """
        sc, searched = self._prepare_single_standard_result()
        body = {
            "query": sc._query,
            "size": 2,
            "_source": self._select,
            "track_total_hits": True,
        }
        res = self._sumo.post("/search", json=body).json()
        return self._handle_single_standard_result_response(res, searched)

    @property
    async def single_standard_result_async(self) -> objects.Document:
        """Async version of :attr:`single_standard_result`."""
        sc, searched = self._prepare_single_standard_result()
        body = {
            "query": sc._query,
            "size": 2,
            "_source": self._select,
            "track_total_hits": True,
        }
        res = (await self._sumo.post_async("/search", json=body)).json()
        return self._handle_single_standard_result_response(res, searched)

    def _plan_standard_result_keys(
        self,
    ) -> list[tuple[SearchContext, dict[str, Any], list[dict[str, Any]]]]:
        name, candidates = self._resolve_standard_result_identities(
            require_single_variant=False
        )
        state = self._id_state
        if "fmu.case.uuid" not in state.eq:
            raise IncompleteStandardResultQueryError(
                "standard_result_keys() requires a pinned case; narrow with "
                ".filter(uuid=...) or start from a Case, Ensemble, or Realization."
            )
        plans: list[
            tuple[SearchContext, dict[str, Any], list[dict[str, Any]]]
        ] = []
        for identity in candidates:
            sc = self._context_for_identity(identity)
            base_key: dict[str, Any] = {
                "standard_result": name,
                "cls": identity.object_class.value,
            }
            missing_kwargs: list[str] = []
            for path in identity.paths:
                kwarg = self._kwarg_for_identity_path(path)
                if path in state.eq:
                    base_key[kwarg] = state.eq[path]
                else:
                    missing_kwargs.append(kwarg)
            sources = [
                {k: {"terms": {"field": _ES_FIELD_FOR_KWARG[k]}}}
                for k in missing_kwargs
            ]
            plans.append((sc, base_key, sources))
        return plans

    def standard_result_keys(self) -> list[dict[str, Any]]:
        """List complete semantic filter dicts for all unique standard result instances in a case.

        Requires a pinned case (e.g. ``case.filter(standard_result=...)`` or
        ``exp.filter(uuid=..., standard_result=...)``). For cheaper projections
        across realizations, use :meth:`distinct`.

        Each returned dict includes all identity filter kwargs (including
        ``standard_result`` and ``cls``) and can be unpacked into
        ``exp.filter(**key).single_standard_result`` (using ``exp.hidden`` if
        discovered on a hidden context).
        """
        results: list[dict[str, Any]] = []
        for sc, base_key, sources in self._plan_standard_result_keys():
            if not sources:
                body = {
                    "query": sc._query,
                    "size": 1,
                    "_source": False,
                    "track_total_hits": False,
                }
                res = self._sumo.post("/search", json=body).json()
                if res["hits"]["hits"]:
                    results.append(base_key)
            else:
                for bucket in sc.get_composite_buckets(sources):
                    formatted = self._format_distinct_key(bucket["key"])
                    results.append({**base_key, **formatted})
        return results

    async def standard_result_keys_async(self) -> list[dict[str, Any]]:
        """Async version of :meth:`standard_result_keys`."""
        results: list[dict[str, Any]] = []
        for sc, base_key, sources in self._plan_standard_result_keys():
            if not sources:
                body = {
                    "query": sc._query,
                    "size": 1,
                    "_source": False,
                    "track_total_hits": False,
                }
                res = (
                    await self._sumo.post_async("/search", json=body)
                ).json()
                if res["hits"]["hits"]:
                    results.append(base_key)
            else:
                for bucket in await sc.get_composite_buckets_async(sources):
                    formatted = self._format_distinct_key(bucket["key"])
                    results.append({**base_key, **formatted})
        return results

    def _build_distinct_sources(
        self, fields: tuple[str, ...], *, include_missing: bool
    ) -> list[dict[str, Any]]:
        if not fields:
            raise ValueError("At least one field name is required.")
        if len(set(fields)) != len(fields):
            raise ValueError(
                f"Duplicate field names are not allowed: {fields}."
            )
        sources: list[dict[str, Any]] = []
        for field_name in fields:
            es_field = _ES_FIELD_FOR_KWARG.get(field_name)
            if es_field is None:
                valid = sorted(_ES_FIELD_FOR_KWARG)
                raise ValueError(
                    f"Unknown field {field_name!r}. Valid fields: {valid}."
                )
            terms_spec: dict[str, Any] = {"field": es_field}
            if include_missing:
                terms_spec["missing_bucket"] = True
            sources.append({field_name: {"terms": terms_spec}})
        return sources

    @staticmethod
    def _format_distinct_key(key: dict[str, Any]) -> dict[str, Any]:
        return {
            k: (
                _format_es_timestamp_utc_ms(v)
                if k in _DATE_KWARGS and isinstance(v, (int, float))
                else v
            )
            for k, v in key.items()
        }

    def distinct(
        self, *fields: str, include_missing: bool = False
    ) -> list[dict[str, Any]]:
        """List distinct observed combinations of ``fields`` via paginated composite aggregation.

        Unlike :meth:`get_composite_agg` and :meth:`get_composite_buckets`, this
        accepts filter keyword aliases (such as ``"name"``, ``"fluid_contact"``,
        ``"stage"``, ``"t0"``, ``"t1"``). Note that ``"t0"`` and ``"t1"`` are
        projection aliases only (use :class:`TimeFilter` to filter by time).

        Example::

            fcs.distinct("name", "fluid_contact")
            timed.distinct("t0", "t1", include_missing=True)
        """
        sources = self._build_distinct_sources(
            fields, include_missing=include_missing
        )
        buckets = self.get_composite_buckets(sources)
        return [self._format_distinct_key(b["key"]) for b in buckets]

    async def distinct_async(
        self, *fields: str, include_missing: bool = False
    ) -> list[dict[str, Any]]:
        """Async version of :meth:`distinct`."""
        sources = self._build_distinct_sources(
            fields, include_missing=include_missing
        )
        buckets = await self.get_composite_buckets_async(sources)
        return [self._format_distinct_key(b["key"]) for b in buckets]

    @property
    def surfaces(self) -> SearchContext:
        return self._context_for_class("surface")

    @property
    def tables(self) -> SearchContext:
        return self._context_for_class("table")

    @property
    def cubes(self) -> SearchContext:
        return self._context_for_class("cube")

    @property
    def polygons(self) -> SearchContext:
        return self._context_for_class("polygons")

    @property
    def dictionaries(self) -> SearchContext:
        return self._context_for_class("dictionary")

    @property
    def grids(self) -> SearchContext:
        return self._context_for_class("cpgrid")

    @property
    def grid_properties(self) -> SearchContext:
        return self._context_for_class("cpgrid_property")

    @property
    def parameters(self) -> SearchContext:
        return self.filter(
            complex={
                "bool": {
                    "must": [
                        {"term": {"data.name.keyword": "parameters"}},
                        {"term": {"data.content.keyword": "parameters"}},
                    ],
                    "should": [
                        {
                            "bool": {
                                "must": [
                                    {"term": {"class.keyword": "dictionary"}},
                                    {
                                        "term": {
                                            "fmu.context.stage.keyword": "realization"
                                        }
                                    },
                                ]
                            }
                        },
                        {
                            "bool": {
                                "must": [
                                    {"term": {"class.keyword": "table"}},
                                    {
                                        "terms": {
                                            "fmu.context.stage.keyword": [
                                                "ensemble",
                                                "iteration",
                                            ]
                                        }
                                    },
                                ]
                            }
                        },
                    ],
                    "minimum_should_match": 1,
                }
            }
        )

    def _get_object_by_class_and_uuid(self, cls, uuid) -> Any:
        obj = self.get_object(uuid)
        if obj.metadata["class"] != cls:
            raise ValueError(f"Document of type {cls} not found: {uuid}")
        return obj

    async def _get_object_by_class_and_uuid_async(self, cls, uuid) -> Any:
        obj = await self.get_object_async(uuid)
        if obj.metadata["class"] != cls:
            raise ValueError(f"Document of type {cls} not found: {uuid}")
        return obj

    def get_case_by_uuid(self, uuid: str) -> objects.Case:
        """Get case object by uuid

        Args:
            uuid (str): case uuid

        Returns:
            Case: case object
        """
        return self._get_object_by_class_and_uuid("case", uuid)

    async def get_case_by_uuid_async(self, uuid: str) -> objects.Case:
        """Get case object by uuid

        Args:
            uuid (str): case uuid

        Returns:
            Case: case object
        """
        return await self._get_object_by_class_and_uuid_async("case", uuid)

    def get_ensemble_by_uuid(self, uuid: str) -> objects.Ensemble:
        """Get ensemble object by uuid

        Args:
            uuid (str): ensemble uuid

        Returns: ensemble object
        """
        obj = self.get_object(uuid)
        assert isinstance(obj, objects.Ensemble)
        return obj

    async def get_ensemble_by_uuid_async(self, uuid: str) -> objects.Ensemble:
        """Get ensemble object by uuid

        Args:
            uuid (str): ensemble uuid

        Returns: ensemble object
        """
        obj = await self.get_object_async(uuid)
        assert isinstance(obj, objects.Ensemble)
        return obj

    def get_realization_by_uuid(self, uuid: str) -> objects.Realization:
        """Get realization object by uuid

        Args:
            uuid (str): realization uuid

        Returns: realization object
        """
        obj = self.get_object(uuid)
        assert isinstance(obj, objects.Realization)
        return obj

    async def get_realization_by_uuid_async(
        self, uuid: str
    ) -> objects.Realization:
        """Get realization object by uuid

        Args:
            uuid (str): realization uuid

        Returns: realization object
        """
        obj = await self.get_object_async(uuid)
        assert isinstance(obj, objects.Realization)
        return obj

    def get_surface_by_uuid(self, uuid: str) -> objects.Surface:
        """Get surface object by uuid

        Args:
            uuid (str): surface uuid

        Returns:
            Surface: surface object
        """
        return self._get_object_by_class_and_uuid("surface", uuid)

    async def get_surface_by_uuid_async(self, uuid: str) -> objects.Surface:
        """Get surface object by uuid

        Args:
            uuid (str): surface uuid

        Returns:
            Surface: surface object
        """
        return await self._get_object_by_class_and_uuid_async("surface", uuid)

    def get_polygons_by_uuid(self, uuid: str) -> objects.Polygons:
        """Get polygons object by uuid

        Args:
            uuid (str): polygons uuid

        Returns:
            Polygons: polygons object
        """
        return self._get_object_by_class_and_uuid("polygons", uuid)

    async def get_polygons_by_uuid_async(self, uuid: str) -> objects.Polygons:
        """Get polygons object by uuid

        Args:
            uuid (str): polygons uuid

        Returns:
            Polygons: polygons object
        """
        return await self._get_object_by_class_and_uuid_async("polygons", uuid)

    def get_table_by_uuid(self, uuid: str) -> objects.Table:
        """Get table object by uuid

        Args:
            uuid (str): table uuid

        Returns:
            Table: table object
        """
        return self._get_object_by_class_and_uuid("table", uuid)

    async def get_table_by_uuid_async(self, uuid: str) -> objects.Table:
        """Get table object by uuid

        Args:
            uuid (str): table uuid

        Returns:
            Table: table object
        """
        return await self._get_object_by_class_and_uuid_async("table", uuid)

    def __prepare_verify_aggregation_query(self) -> dict:
        return {
            "query": self._query,
            "size": 0,
            "track_total_hits": True,
            "aggs": {
                k: {"terms": {"field": k + ".keyword", "size": 1}}
                for k in [
                    "fmu.case.uuid",
                    "class",
                    "fmu.ensemble.name",
                    "fmu.entity.uuid",
                    "data.name",
                    "data.tagname",
                    "data.content",
                ]
            },
        }

    def __verify_aggregation_operation(
        self, sres
    ) -> tuple[str, str, str, str, int]:
        tot_hits = sres["hits"]["total"]["value"]
        if tot_hits == 0:
            raise ValueError("No matching realizations found.")
        conflicts = [
            k
            for (k, v) in sres["aggregations"].items()
            if (
                ("sum_other_doc_count" in v)
                and (v["sum_other_doc_count"] > 0)
                or (
                    "buckets" in v
                    and len(v["buckets"]) > 0
                    and v["buckets"][0]["doc_count"] != tot_hits
                )
            )
        ]
        if len(conflicts) > 0:
            raise ValueError(f"Conflicting values for {conflicts}")
        entityuuid = sres["aggregations"]["fmu.entity.uuid"]["buckets"][0][
            "key"
        ]
        caseuuid = sres["aggregations"]["fmu.case.uuid"]["buckets"][0]["key"]
        ensemblename = sres["aggregations"]["fmu.ensemble.name"]["buckets"][0][
            "key"
        ]
        classname = sres["aggregations"]["class"]["buckets"][0]["key"]

        return caseuuid, classname, entityuuid, ensemblename, tot_hits

    def _verify_aggregation_operation(
        self, columns
    ) -> tuple[str, str, str, str, list[str] | None]:
        sc = self if columns is None else self.filter(column=columns)
        query = sc.__prepare_verify_aggregation_query()
        sres = sc._sumo.post("/search", json=query).json()
        caseuuid, classname, entityuuid, ensemblename, tot_hits = (
            sc.__verify_aggregation_operation(sres)
        )

        object_ids = None
        if classname == "surface":
            sc = SearchContext(
                sumo=self._sumo,
            ).filter(
                cls=classname,
                realization=True,
                entity=entityuuid,
                ensemble=ensemblename,
                column=columns,
            )
            if len(sc) > tot_hits:
                object_ids = self.uuids

        return caseuuid, classname, entityuuid, ensemblename, object_ids

    def __prepare_aggregation_spec(
        self,
        caseuuid,
        classname,
        entityuuid,
        ensemblename,
        operation,
        columns,
        object_ids,
    ):
        spec = {
            "case_uuid": caseuuid,
            "class": classname,
            "entity_uuid": entityuuid,
            "ensemble_name": ensemblename,
            "operations": [operation],
        }
        if columns is not None:
            spec["columns"] = columns
        if object_ids is not None:
            spec["object_ids"] = object_ids
        return spec

    def _aggregate(
        self, columns=None, operation=None, no_wait=False
    ) -> objects.Child | httpx.Response:
        caseuuid, classname, entityuuid, ensemblename, object_ids = (
            self._verify_aggregation_operation(columns)
        )
        spec = self.__prepare_aggregation_spec(
            caseuuid,
            classname,
            entityuuid,
            ensemblename,
            operation,
            columns,
            object_ids,
        )
        try:
            res = self._sumo.post("/aggregations", json=spec)
        except httpx.HTTPStatusError as ex:
            print(ex.response.reason_phrase)
            print(ex.response.text)
            raise
        if no_wait:
            return res
        # ELSE
        res = self._sumo.poll(res).json()
        return self._to_sumo(res)

    def aggregate(
        self, columns=None, operation=None, no_wait=False
    ) -> objects.Child | httpx.Response:
        assert columns is None or len(columns) == 1, (
            "Exactly one column required for collection aggregation."
        )
        sc = self.filter(realization=True, column=columns)
        if len(sc.hidden) > 0:
            sc = sc.hidden
        return sc._aggregate(
            columns=columns, operation=operation, no_wait=no_wait
        )

    def batch_aggregate(self, columns=None, operation=None, no_wait=False):
        """Aggregate one or more columns for the current context.

        Args:
            columns: list of column names or regular expressions for column names.
            operation: must be "collection"
            no_wait: set to True if the client handles polling itself.

        Returns:
            list of column names that occur in the current context and match the names/patterns.
        """
        assert operation == "collection"
        assert type(columns) is list and len(columns) > 0
        assert len(columns) < 1000, (
            "Maximum 1000 columns allowed for a single call to batch_aggregate."
        )
        sc = self.filter(realization=True, column=columns)
        if len(sc.hidden) > 0:
            sc = sc.hidden
        res = sc._aggregate(columns=columns, operation=operation, no_wait=True)
        assert type(res) is httpx.Response
        if no_wait:
            return res
        # ELSE
        return self._sumo.poll(res)

    async def _verify_aggregation_operation_async(
        self, columns
    ) -> tuple[str, str, str, str, list[str] | None]:
        sc = self if columns is None else self.filter(column=columns)
        query = sc.__prepare_verify_aggregation_query()
        sres = (await self._sumo.post_async("/search", json=query)).json()
        caseuuid, classname, entityuuid, ensemblename, tot_hits = (
            sc.__verify_aggregation_operation(sres)
        )

        object_ids = None
        if classname == "surface":
            sc = SearchContext(
                sumo=self._sumo,
            ).filter(
                cls=classname,
                realization=True,
                entity=entityuuid,
                ensemble=ensemblename,
                column=columns,
            )
            if (await sc.length_async()) > tot_hits:
                object_ids = await self.uuids_async

        return caseuuid, classname, entityuuid, ensemblename, object_ids

    async def _aggregate_async(
        self, columns=None, operation=None, no_wait=False
    ) -> objects.Child | httpx.Response:
        (
            caseuuid,
            classname,
            entityuuid,
            ensemblename,
            object_ids,
        ) = await self._verify_aggregation_operation_async(columns)
        spec = self.__prepare_aggregation_spec(
            caseuuid,
            classname,
            entityuuid,
            ensemblename,
            operation,
            columns,
            object_ids,
        )
        try:
            res = await self._sumo.post_async("/aggregations", json=spec)
        except httpx.HTTPStatusError as ex:
            print(ex.response.reason_phrase)
            print(ex.response.text)
            raise
        if no_wait:
            return res
        # ELSE
        res = (await self._sumo.poll_async(res)).json()
        return self._to_sumo(res)

    async def aggregate_async(
        self, columns=None, operation=None, no_wait=False
    ) -> objects.Child | httpx.Response:
        assert columns is None or len(columns) == 1, (
            "Exactly one column required for collection aggregation."
        )
        sc = self.filter(realization=True, column=columns)
        length_hidden = await sc.hidden.length_async()
        if length_hidden > 0:
            sc = sc.hidden
        return await sc._aggregate_async(
            columns=columns, operation=operation, no_wait=no_wait
        )

    async def batch_aggregate_async(
        self, columns=None, operation=None, no_wait=False
    ):
        """Aggregate one or more columns for the current context.

        Args:
            columns: list of column names or regular expressions for column names.
            operation: must be "collection"
            no_wait: set to True if the client handles polling itself.

        Returns:
            list of column names that occur in the current context and match the names/patterns.
        """
        assert operation == "collection"
        assert type(columns) is list and len(columns) > 0
        assert len(columns) < 1000, (
            "Maximum 1000 columns allowed for a single call to batch_aggregate_async."
        )
        sc = self.filter(realization=True, column=columns)
        length_hidden = await sc.hidden.length_async()
        if length_hidden > 0:
            sc = sc.hidden
        res = await sc._aggregate_async(
            columns=columns, operation=operation, no_wait=True
        )
        assert type(res) is httpx.Response
        if no_wait:
            return res
        # ELSE
        return await self._sumo.poll_async(res)

    def aggregation(
        self, column=None, operation=None, no_wait=False
    ) -> objects.Child | httpx.Response:
        assert operation is not None
        assert column is None or isinstance(column, str)
        sc = self.filter(aggregation=operation, column=column)
        numaggs = len(sc)
        assert numaggs <= 1
        if numaggs == 1:
            agg = sc.single
            assert isinstance(agg, objects.Child)
            ts = agg.metadata["_sumo"]["timestamp"]
            reals = self.filter(
                realization=True,
                complex={"range": {"_sumo.timestamp": {"lt": ts}}},
            ).realizationids
            if set(reals) == set(
                agg.metadata["fmu"]["aggregation"]["realization_ids"]
            ) and len(reals) == len(self.filter(realization=True)):
                return agg
        # ELSE
        return self.filter(realization=True).aggregate(
            columns=[column] if column is not None else None,
            operation=operation,
            no_wait=no_wait,
        )

    async def aggregation_async(
        self, column=None, operation=None, no_wait=False
    ) -> objects.Child | httpx.Response:
        assert operation is not None
        assert column is None or isinstance(column, str)
        sc = self.filter(aggregation=operation, column=column)
        numaggs = await sc.length_async()
        assert numaggs <= 1
        if numaggs == 1:
            agg = await sc.single_async
            assert isinstance(agg, objects.Child)
            ts = agg.metadata["_sumo"]["timestamp"]
            reals = await self.filter(
                realization=True,
                complex={"range": {"_sumo.timestamp": {"lt": ts}}},
            ).realizationids_async
            if (
                set(reals)
                == set(agg.metadata["fmu"]["aggregation"]["realization_ids"])
                and len(reals)
                == await self.filter(realization=True).length_async()
            ):
                return agg
        # ELSE
        return await self.filter(realization=True).aggregate_async(
            columns=[column] if column is not None else None,
            operation=operation,
            no_wait=no_wait,
        )

    @deprecation.deprecated(
        details="Use the method 'aggregate' instead, with parameter 'operation'."
    )
    def min(self):
        return self.aggregate(operation="min")

    @deprecation.deprecated(
        details="Use the method 'aggregate' instead, with parameter 'operation'."
    )
    def max(self):
        return self.aggregate(operation="max")

    @deprecation.deprecated(
        details="Use the method 'aggregate' instead, with parameter 'operation'."
    )
    def mean(self):
        return self.aggregate(operation="mean")

    @deprecation.deprecated(
        details="Use the method 'aggregate' instead, with parameter 'operation'."
    )
    def std(self):
        return self.aggregate(operation="std")

    @deprecation.deprecated(
        details="Use the method 'aggregate' instead, with parameter 'operation'."
    )
    def p10(self):
        return self.aggregate(operation="p10")

    @deprecation.deprecated(
        details="Use the method 'aggregate' instead, with parameter 'operation'."
    )
    def p50(self):
        return self.aggregate(operation="p50")

    @deprecation.deprecated(
        details="Use the method 'aggregate' instead, with parameter 'operation'."
    )
    def p90(self):
        return self.aggregate(operation="p90")

    @property
    def realizationids(self) -> list[int]:
        """List of unique realization ids."""
        return self.get_field_values("fmu.realization.id")

    @property
    async def realizationids_async(self) -> list[int]:
        """List of unique realization ids."""
        return await self.get_field_values_async("fmu.realization.id")

    @property
    def stratcolumnidentifiers(self) -> list[str]:
        """List of unique stratigraphic column names."""
        return self.get_field_values(
            "masterdata.smda.stratigraphic_column.identifier.keyword"
        )

    @property
    async def stratcolumnidentifiers_async(self) -> list[str]:
        """List of unique stratigraphic column names."""
        return await self.get_field_values_async(
            "masterdata.smda.stratigraphic_column.identifier.keyword"
        )

    @property
    def fieldidentifiers(self) -> list[str]:
        """List of unique field names."""
        return self.get_field_values(
            "masterdata.smda.field.identifier.keyword"
        )

    @property
    async def fieldidentifiers_async(self) -> list[str]:
        """List of unique field names."""
        return await self.get_field_values_async(
            "masterdata.smda.field.identifier.keyword"
        )

    @property
    def users(self) -> list[str]:
        """List of unique user names."""
        return self.get_field_values("fmu.case.user.id.keyword")

    @property
    async def users_async(self) -> list[str]:
        """List of unique user names."""
        return await self.get_field_values_async("fmu.case.user.id.keyword")

    @property
    def statuses(self) -> list[str]:
        """List of unique case statuses."""
        return self.get_field_values("_sumo.status.keyword")

    @property
    async def statuses_async(self) -> list[str]:
        """List of unique case statuses."""
        return await self.get_field_values_async("_sumo.status.keyword")

    @property
    def columns(self) -> list[str]:
        """List of unique column names."""
        return self.get_field_values("data.spec.columns.keyword")

    @property
    async def columns_async(self) -> list[str]:
        """List of unique column names."""
        return await self.get_field_values_async("data.spec.columns.keyword")

    @property
    def contents(self) -> list[str]:
        """List of unique contents."""
        return self.get_field_values("data.content.keyword")

    @property
    async def contents_async(self) -> list[str]:
        """List of unique contents."""
        return await self.get_field_values_async("data.content.keyword")

    @property
    def vertical_domains(self) -> list[str]:
        """List of unique object vertical domains."""
        return self.get_field_values("data.vertical_domain.keyword")

    @property
    async def vertical_domains_async(self) -> list[str]:
        """List of unique object vertical domains."""
        return await self.get_field_values_async(
            "data.vertical_domain.keyword"
        )

    @property
    def stages(self) -> list[str]:
        """List of unique stages."""
        return self.get_field_values("fmu.context.stage.keyword")

    @property
    async def stages_async(self) -> list[str]:
        """List of unique stages."""
        return await self.get_field_values_async("fmu.context.stage.keyword")

    @property
    def aggregations(self) -> list[str]:
        """List of unique object aggregation operations."""
        return self.get_field_values("fmu.aggregation.operation.keyword")

    @property
    async def aggregations_async(self) -> list[str]:
        """List of unique object aggregation operations."""
        return await self.get_field_values_async(
            "fmu.aggregation.operation.keyword"
        )

    @property
    def dataformats(self) -> list[str]:
        """List of unique data.format values."""
        return self.get_field_values("data.format.keyword")

    @property
    async def dataformats_async(self) -> list[str]:
        """List of unique data.format values."""
        return await self.get_field_values_async("data.format.keyword")

    @property
    def tags(self) -> list[str]:
        """List of unique object tags."""
        return self.get_field_values("tags.keyword")

    @property
    async def tags_async(self) -> list[str]:
        """List of unique object tags."""
        return await self.get_field_values_async("tags.keyword")

    @property
    def tagnames(self) -> list[str]:
        """List of unique object tagnames."""
        return self.get_field_values("data.tagname.keyword")

    @property
    async def tagnames_async(self) -> list[str]:
        """List of unique object tagnames."""
        return await self.get_field_values_async("data.tagname.keyword")

    @property
    def names(self) -> list[str]:
        """List of unique object names."""
        return self.get_field_values("data.name.keyword")

    @property
    async def names_async(self) -> list[str]:
        """List of unique object names."""
        return await self.get_field_values_async("data.name.keyword")

    @property
    def classes(self) -> list[str]:
        """List of class names."""
        return self.get_field_values("class.keyword")

    @property
    async def classes_async(self) -> list[str]:
        """List of class names."""
        return await self.get_field_values_async("class.keyword")

    @property
    def standard_results(self) -> list[str]:
        """List of standard result names."""
        return self.get_field_values("data.standard_result.name.keyword")

    @property
    async def standard_results_async(self) -> list[str]:
        """List of standard result names."""
        return await self.get_field_values_async(
            "data.standard_result.name.keyword"
        )

    @property
    def fluid_contacts(self) -> list[str]:
        """List of unique fluid contact types."""
        return self.get_field_values("data.fluid_contact.contact.keyword")

    @property
    async def fluid_contacts_async(self) -> list[str]:
        """List of unique fluid contact types."""
        return await self.get_field_values_async(
            "data.fluid_contact.contact.keyword"
        )

    @property
    def property_attributes(self) -> list[str]:
        """List of unique property attributes."""
        return self.get_field_values("data.property.attribute.keyword")

    @property
    async def property_attributes_async(self) -> list[str]:
        """List of unique property attributes."""
        return await self.get_field_values_async(
            "data.property.attribute.keyword"
        )

    @property
    def geometry_names(self) -> list[str]:
        """List of unique linked geometry names."""
        return self.get_field_values("data.geometry.name.keyword")

    @property
    async def geometry_names_async(self) -> list[str]:
        """List of unique linked geometry names."""
        return await self.get_field_values_async("data.geometry.name.keyword")

    @property
    def entities(self) -> list[str]:
        """List of entity uuids."""
        return self.get_field_values("fmu.entity.uuid.keyword")

    @property
    async def entities_async(self) -> list[str]:
        """List of entity uuids."""
        return await self.get_field_values_async("fmu.entity.uuid.keyword")

    @property
    def asset_names(self) -> list[str]:
        """List of asset names."""
        return self.get_field_values("access.asset.name.keyword")

    @property
    async def asset_names_async(self) -> list[str]:
        """List of asset names."""
        return await self.get_field_values_async("access.asset.name.keyword")

    @property
    def affiliates(self) -> list[str]:
        """List of affiliate roles."""
        return self.get_field_values("access.affiliate_roles.keyword")

    @property
    async def affiliates_async(self) -> list[str]:
        """List of affiliate roles."""
        return await self.get_field_values_async(
            "access.affiliate_roles.keyword"
        )


def _gen_filter_doc(spec):
    fmap = {
        _gen_filter_id: "Id",
        _gen_filter_bool: "Boolean",
        _gen_filter_name: "Name",
        _gen_filter_gen: "General",
        _gen_filter_time: "Time",
        _gen_filter_complex: "Complex",
    }
    ret = """\
Filter SearchContext.

Apply additional filters to SearchContext and return a new
filtered instance.

The filters (specified as keyword args) are of these formats:

"""
    for gen, name in fmap.items():
        ret = ret + f"    {name}:  {gen.__doc__}\n"
    ret = (
        ret
        + """
Args:

"""
    )
    for name in sorted(spec.keys()):
        gen, property = spec[name]
        if gen in [_gen_filter_complex, _gen_filter_none]:
            continue
        typ = fmap.get(gen)
        if typ is not None:
            if property is None:
                ret = ret + f"    {name} ({typ})\n"
            else:
                ret = ret + f'    {name} ({typ}): "{property}"\n'
    ret = ret + "    has (Complex)\n"
    ret = ret + "    complex (Complex)\n"
    ret = (
        ret
        + """
Returns:
    SearchContext: A filtered SearchContext.

Examples:

    Match one value::

        surfs = case.surfaces.filter(
                    ensemble="iter-0",
                    name="my_surface_name"
                )

    Match multiple values::

        surfs = case.surfaces.filter(
                    name=["one_name", "another_name"]
                )

    Get aggregated surfaces with specific operation::

        surfs = case.surfaces.filter(
                    aggregation="max"
                )

    Get all aggregated surfaces::

        surfs = case.surfaces.filter(
                    aggregation=True
                )

    Get all non-aggregated surfaces::

        surfs = case.surfaces.filter(
                    aggregation=False
                )

"""
    )
    return ret


SearchContext.filter.__doc__ = _gen_filter_doc(_filterspec)
