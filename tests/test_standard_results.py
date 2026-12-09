"""Offline unit tests for fluent standard result uniqueness and discovery."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from fmu.sumo.explorer import (
    IncompleteStandardResultQueryError,
    MultipleStandardResultsError,
    StandardResultError,
    StandardResultNotFoundError,
)
from fmu.sumo.explorer.objects import (
    Case,
    CPGrid,
    CPGridProperty,
    Ensemble,
    Realization,
    SearchContext,
    Surface,
    Table,
)

CASE_UUID = "15ce3b84-766f-4c93-9050-b154861f9100"
ENS_UUID = "25ce3b84-766f-4c93-9050-b154861f9100"
REAL_UUID = "35ce3b84-766f-4c93-9050-b154861f9100"


class _FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeSumoClient:
    """Minimal in-memory mock of SumoClient recording POST/DELETE payloads."""

    def __init__(self, responses: list[dict[str, Any]] | None = None) -> None:
        self._responses = list(responses or [])
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def _next(self, method: str, endpoint: str, payload: Any) -> _FakeResponse:
        if payload is not None:
            json.dumps(payload)
        self.calls.append((method, endpoint, payload))
        if endpoint == "/pit" and method == "POST":
            return _FakeResponse({"id": "pit-1"})
        if endpoint == "/pit" and method == "DELETE":
            return _FakeResponse({"succeeded": True})
        if not self._responses:
            raise AssertionError(
                f"Unexpected {method} {endpoint} with no queued response"
            )
        return _FakeResponse(self._responses.pop(0))

    def post(
        self, endpoint: str, json: Any = None, params: Any = None
    ) -> _FakeResponse:
        return self._next("POST", endpoint, json)

    def delete(self, endpoint: str, params: Any = None) -> _FakeResponse:
        return self._next("DELETE", endpoint, params)

    async def post_async(
        self, endpoint: str, json: Any = None, params: Any = None
    ) -> _FakeResponse:
        return self._next("POST", endpoint, json)

    async def delete_async(
        self, endpoint: str, params: Any = None
    ) -> _FakeResponse:
        return self._next("DELETE", endpoint, params)


def _make_surface_hit(
    doc_id: str = "doc-1",
    *,
    name: str = "TopVolantis",
    contact: str = "owc",
) -> dict[str, Any]:
    return {
        "_id": doc_id,
        "_source": {
            "class": "surface",
            "access": {"asset": {"name": "Drogon"}},
            "fmu": {
                "case": {"uuid": CASE_UUID, "name": "drogon"},
                "ensemble": {"name": "iter-0", "uuid": ENS_UUID},
                "realization": {"id": 0, "uuid": REAL_UUID},
                "context": {"stage": "realization"},
            },
            "data": {
                "name": name,
                "content": "fluid_contact",
                "standard_result": {"name": "fluid_contact_surface"},
                "fluid_contact": {"contact": contact, "truncated": False},
            },
        },
    }


def _make_case(sumo: _FakeSumoClient) -> Case:
    return Case(
        sumo,  # type: ignore[arg-type]
        {
            "_id": CASE_UUID,
            "_source": {
                "class": "case",
                "fmu": {"case": {"uuid": CASE_UUID, "name": "drogon"}},
                "access": {"asset": {"name": "Drogon"}},
            },
        },
    )


def _make_ensemble(sumo: _FakeSumoClient) -> Ensemble:
    return Ensemble(
        sumo,  # type: ignore[arg-type]
        {
            "_id": ENS_UUID,
            "_source": {
                "class": "ensemble",
                "fmu": {
                    "case": {"uuid": CASE_UUID, "name": "drogon"},
                    "ensemble": {"uuid": ENS_UUID, "name": "iter-0"},
                },
                "access": {"asset": {"name": "Drogon"}},
            },
        },
    )


def _make_realization(sumo: _FakeSumoClient, real_id: int = 0) -> Realization:
    return Realization(
        sumo,  # type: ignore[arg-type]
        {
            "_id": REAL_UUID,
            "_source": {
                "class": "realization",
                "fmu": {
                    "case": {"uuid": CASE_UUID, "name": "drogon"},
                    "ensemble": {"uuid": ENS_UUID, "name": "iter-0"},
                    "realization": {
                        "uuid": REAL_UUID,
                        "name": f"realization-{real_id}",
                        "id": real_id,
                    },
                },
                "access": {"asset": {"name": "Drogon"}},
            },
        },
    )


def test_single_standard_result_fluent_and_contexts() -> None:
    hit = _make_surface_hit()
    response = {"hits": {"total": {"value": 1}, "hits": [hit]}}

    # 1. Fluent from bare SearchContext
    sumo = _FakeSumoClient([response])
    sc = SearchContext(sumo)  # type: ignore[arg-type]
    doc = sc.filter(
        uuid=CASE_UUID,
        ensemble="iter-0",
        realization=0,
        standard_result="fluid_contact_surface",
        name="TopVolantis",
        fluid_contact="owc",
    ).single_standard_result
    assert isinstance(doc, Surface)
    assert doc.uuid == "doc-1"
    assert len(sumo.calls) == 1
    assert sumo.calls[0][2]["size"] == 2
    sent_query = sumo.calls[0][2]["query"]
    assert {"exists": {"field": "fmu.aggregation.operation"}} in sent_query[
        "bool"
    ]["must_not"]

    # 2. From Realization context (uuid, ensemble, realization already pinned)
    sumo = _FakeSumoClient([response])
    real = _make_realization(sumo)
    doc = real.filter(
        standard_result="fluid_contact_surface",
        name="TopVolantis",
        fluid_contact="owc",
    ).single_standard_result
    assert isinstance(doc, Surface)

    # 3. Ensemble singleton from Ensemble context
    table_hit = {
        "_id": "params-1",
        "_source": {
            "class": "table",
            "access": {"asset": {"name": "Drogon"}},
            "fmu": {
                "case": {"uuid": CASE_UUID, "name": "drogon"},
                "ensemble": {"name": "iter-0", "uuid": ENS_UUID},
                "context": {"stage": "ensemble"},
            },
            "data": {
                "name": "parameters",
                "standard_result": {"name": "parameters"},
            },
        },
    }
    sumo = _FakeSumoClient(
        [{"hits": {"total": {"value": 1}, "hits": [table_hit]}}]
    )
    ens = _make_ensemble(sumo)
    params = ens.filter(standard_result="parameters").single_standard_result
    assert isinstance(params, Table)
    must_not = sumo.calls[0][2]["query"]["bool"]["must_not"]
    assert {"exists": {"field": "fmu.realization.id"}} in must_not
    assert {"exists": {"field": "fmu.aggregation.operation"}} in must_not


def test_single_standard_result_validation_guards_make_no_http_calls() -> None:
    sumo = _FakeSumoClient()
    sc = SearchContext(sumo)  # type: ignore[arg-type]

    # Missing standard_result
    with pytest.raises(StandardResultError, match="standard_result"):
        _ = sc.filter(uuid=CASE_UUID).single_standard_result

    # Incomplete fluid_contact_surface
    with pytest.raises(
        IncompleteStandardResultQueryError, match="fluid_contact"
    ) as exc_info:
        _ = sc.filter(
            uuid=CASE_UUID,
            ensemble="iter-0",
            realization=0,
            standard_result="fluid_contact_surface",
            name="TopVolantis",
        ).single_standard_result
    assert isinstance(exc_info.value, ValueError)

    # realization=True (existence) does NOT satisfy scalar realization ID
    with pytest.raises(
        IncompleteStandardResultQueryError, match="realization"
    ):
        _ = sc.filter(
            uuid=CASE_UUID,
            ensemble="iter-0",
            realization=True,
            standard_result="fluid_contact_surface",
            name="TopVolantis",
            fluid_contact="owc",
        ).single_standard_result

    # Contradictory scalar filters (realization=0 then realization=1)
    with pytest.raises(StandardResultError, match="Conflicting"):
        _ = (
            sc.filter(
                uuid=CASE_UUID,
                ensemble="iter-0",
                realization=0,
                standard_result="field_outline",
            )
            .filter(realization=1)
            .single_standard_result
        )

    # Contradictory existence filter (realization=True on ensemble singleton)
    with pytest.raises(StandardResultError, match="incompatible"):
        _ = sc.filter(
            uuid=CASE_UUID,
            ensemble="iter-0",
            realization=True,
            standard_result="parameters",
        ).single_standard_result

    # Unverified sim2sumo standard result raises clear unsupported error
    with pytest.raises(StandardResultError, match="not yet defined"):
        _ = sc.filter(
            uuid=CASE_UUID,
            ensemble="iter-0",
            realization=0,
            standard_result="simulationtimeseries",
        ).single_standard_result

    assert sumo.calls == []


def test_projected_realization_does_not_falsely_pin_none_fields() -> None:
    sumo = _FakeSumoClient()
    projected_real = Realization(
        sumo,  # type: ignore[arg-type]
        {"_id": REAL_UUID, "_source": {"class": "realization"}},
    )
    assert projected_real._id_state.eq == {}
    with pytest.raises(
        IncompleteStandardResultQueryError, match="fmu.case.uuid"
    ):
        _ = projected_real.filter(
            standard_result="field_outline"
        ).single_standard_result
    assert sumo.calls == []


def test_not_found_and_multiple_errors() -> None:
    sumo = _FakeSumoClient([{"hits": {"total": {"value": 0}, "hits": []}}])
    real = _make_realization(sumo)
    with pytest.raises(StandardResultNotFoundError):
        _ = real.filter(
            standard_result="fluid_contact_surface",
            name="TopVolantis",
            fluid_contact="owc",
        ).single_standard_result

    sumo = _FakeSumoClient(
        [
            {
                "hits": {
                    "total": {"value": 2},
                    "hits": [
                        _make_surface_hit("doc-1"),
                        _make_surface_hit("doc-2"),
                    ],
                }
            }
        ]
    )
    real = _make_realization(sumo)
    with pytest.raises(MultipleStandardResultsError, match="found 2"):
        _ = real.filter(
            standard_result="fluid_contact_surface",
            name="TopVolantis",
            fluid_contact="owc",
        ).single_standard_result


def test_grid_model_static_multi_variant() -> None:
    grid_hit = {
        "_id": "grid-1",
        "_source": {
            "class": "cpgrid",
            "access": {"asset": {"name": "Drogon"}},
            "fmu": {
                "case": {"uuid": CASE_UUID, "name": "drogon"},
                "ensemble": {"name": "iter-0", "uuid": ENS_UUID},
                "realization": {"id": 0, "uuid": REAL_UUID},
            },
            "data": {
                "name": "Geogrid",
                "standard_result": {"name": "grid_model_static"},
            },
        },
    }
    prop_hit = {
        "_id": "prop-1",
        "_source": {
            "class": "cpgrid_property",
            "access": {"asset": {"name": "Drogon"}},
            "fmu": {
                "case": {"uuid": CASE_UUID, "name": "drogon"},
                "ensemble": {"name": "iter-0", "uuid": ENS_UUID},
                "realization": {"id": 0, "uuid": REAL_UUID},
            },
            "data": {
                "name": "PHIT",
                "standard_result": {"name": "grid_model_static"},
                "geometry": {"name": "Geogrid"},
                "property": {"attribute": "porosity"},
            },
        },
    }
    sumo = _FakeSumoClient(
        [
            {"hits": {"total": {"value": 1}, "hits": [grid_hit]}},
            {"hits": {"total": {"value": 1}, "hits": [prop_hit]}},
        ]
    )
    real = _make_realization(sumo)
    gms = real.filter(standard_result="grid_model_static")

    # Ambiguous without narrowing class
    with pytest.raises(
        IncompleteStandardResultQueryError, match="multiple classes"
    ):
        _ = gms.filter(name="Geogrid").single_standard_result

    # Narrow via existing .grids / .grid_properties
    grid = gms.grids.filter(name="Geogrid").single_standard_result
    assert isinstance(grid, CPGrid)

    prop = gms.grid_properties.filter(
        geometry_name="Geogrid", property_attribute="porosity"
    ).single_standard_result
    assert isinstance(prop, CPGridProperty)


def test_standard_result_keys_portable_roundtrip_and_unknown_enum() -> None:
    sumo = _FakeSumoClient(
        [
            {
                "pit_id": "pit-1",
                "aggregations": {
                    "composite": {
                        "buckets": [
                            {
                                "key": {
                                    "name": "TopVolantis",
                                    "fluid_contact": "owc",
                                },
                                "doc_count": 1,
                            },
                            # Newer contact unknown to older fmu-datamodels must not crash
                            {
                                "key": {
                                    "name": "TopVolantis",
                                    "fluid_contact": "future_contact",
                                },
                                "doc_count": 1,
                            },
                        ]
                    }
                },
            },
            # Round-trip fetch from fresh SearchContext and same context
            {"hits": {"total": {"value": 1}, "hits": [_make_surface_hit()]}},
            {"hits": {"total": {"value": 1}, "hits": [_make_surface_hit()]}},
        ]
    )
    real = _make_realization(sumo)
    fcs = real.filter(standard_result="fluid_contact_surface")

    keys = fcs.standard_result_keys()
    assert keys == [
        {
            "standard_result": "fluid_contact_surface",
            "cls": "surface",
            "uuid": CASE_UUID,
            "ensemble": "iter-0",
            "realization": 0,
            "name": "TopVolantis",
            "fluid_contact": "owc",
        },
        {
            "standard_result": "fluid_contact_surface",
            "cls": "surface",
            "uuid": CASE_UUID,
            "ensemble": "iter-0",
            "realization": 0,
            "name": "TopVolantis",
            "fluid_contact": "future_contact",
        },
    ]

    # Complete portable dict works from both a fresh context and the same context
    doc = SearchContext(sumo).filter(**keys[0]).single_standard_result  # type: ignore[arg-type]
    same_ctx_doc = fcs.filter(**keys[0]).single_standard_result
    assert isinstance(doc, Surface)
    assert isinstance(same_ctx_doc, Surface)


def test_standard_result_keys_grid_variants_and_fully_pinned() -> None:
    # 1. Multi-variant grid_model_static enumerates both cpgrid & cpgrid_property
    sumo = _FakeSumoClient(
        [
            {
                "pit_id": "pit-1",
                "aggregations": {
                    "composite": {
                        "buckets": [
                            {"key": {"name": "Geogrid"}, "doc_count": 1}
                        ]
                    }
                },
            },
            {
                "pit_id": "pit-1",
                "aggregations": {
                    "composite": {
                        "buckets": [
                            {
                                "key": {
                                    "geometry_name": "Geogrid",
                                    "property_attribute": "porosity",
                                },
                                "doc_count": 1,
                            }
                        ]
                    }
                },
            },
        ]
    )
    real = _make_realization(sumo)
    keys = real.filter(
        standard_result="grid_model_static"
    ).standard_result_keys()
    assert keys == [
        {
            "standard_result": "grid_model_static",
            "cls": "cpgrid",
            "uuid": CASE_UUID,
            "ensemble": "iter-0",
            "realization": 0,
            "name": "Geogrid",
        },
        {
            "standard_result": "grid_model_static",
            "cls": "cpgrid_property",
            "uuid": CASE_UUID,
            "ensemble": "iter-0",
            "realization": 0,
            "geometry_name": "Geogrid",
            "property_attribute": "porosity",
        },
    ]

    # 2. Fully pinned context performs a 1-hit existence check (no PIT)
    sumo = _FakeSumoClient(
        [
            {"hits": {"hits": [{"_id": "doc-1"}]}},
            {"hits": {"hits": []}},
        ]
    )
    real = _make_realization(sumo)
    full = real.filter(
        standard_result="fluid_contact_surface",
        name="TopVolantis",
        fluid_contact="owc",
    )
    assert full.standard_result_keys() == [
        {
            "standard_result": "fluid_contact_surface",
            "cls": "surface",
            "uuid": CASE_UUID,
            "ensemble": "iter-0",
            "realization": 0,
            "name": "TopVolantis",
            "fluid_contact": "owc",
        }
    ]
    assert full.standard_result_keys() == []


def test_discovery_properties_and_distinct() -> None:
    t0_ms = int(datetime(2020, 1, 1, tzinfo=UTC).timestamp() * 1000)
    t1_ms = int(datetime(2021, 1, 1, tzinfo=UTC).timestamp() * 1000)

    sumo = _FakeSumoClient(
        [
            # fluid_contacts (cardinality + terms)
            {"aggregations": {"agg": {"value": 2}}},
            {
                "aggregations": {
                    "values": {
                        "buckets": [
                            {"key": "fwl", "doc_count": 3},
                            {"key": "owc", "doc_count": 5},
                        ]
                    }
                }
            },
            # distinct("name", "fluid_contact")
            {
                "pit_id": "pit-1",
                "aggregations": {
                    "composite": {
                        "buckets": [
                            {
                                "key": {
                                    "name": "TopVolantis",
                                    "fluid_contact": "owc",
                                },
                                "doc_count": 10,
                            }
                        ]
                    }
                },
            },
            # distinct("t0", "t1", include_missing=True)
            {
                "pit_id": "pit-1",
                "aggregations": {
                    "composite": {
                        "buckets": [
                            {"key": {"t0": t0_ms, "t1": None}, "doc_count": 1},
                            {
                                "key": {"t0": t0_ms, "t1": t1_ms},
                                "doc_count": 1,
                            },
                        ]
                    }
                },
            },
        ]
    )
    case = _make_case(sumo)
    fcs = case.filter(standard_result="fluid_contact_surface")

    assert fcs.fluid_contacts == ["fwl", "owc"]
    assert fcs.distinct("name", "fluid_contact") == [
        {"name": "TopVolantis", "fluid_contact": "owc"}
    ]
    assert fcs.distinct("t0", "t1", include_missing=True) == [
        {"t0": "2020-01-01T00:00:00Z", "t1": None},
        {"t0": "2020-01-01T00:00:00Z", "t1": "2021-01-01T00:00:00Z"},
    ]

    with pytest.raises(ValueError, match="Unknown field"):
        fcs.distinct("not_a_field")

    with pytest.raises(ValueError, match="At least one field"):
        fcs.distinct()

    with pytest.raises(ValueError, match="Duplicate field"):
        fcs.distinct("name", "name")


def test_distinct_preserves_milliseconds_and_stage() -> None:
    sumo = _FakeSumoClient(
        [
            {
                "pit_id": "pit-1",
                "aggregations": {
                    "composite": {
                        "buckets": [
                            {
                                "key": {"t0": -1, "stage": "realization"},
                                "doc_count": 1,
                            },
                            {
                                "key": {"t0": 1, "stage": "realization"},
                                "doc_count": 1,
                            },
                            {
                                "key": {"t0": 999, "stage": "realization"},
                                "doc_count": 1,
                            },
                        ]
                    }
                },
            }
        ]
    )
    sc = SearchContext(sumo)  # type: ignore[arg-type]
    assert sc.distinct("t0", "stage") == [
        {"t0": "1969-12-31T23:59:59.999Z", "stage": "realization"},
        {"t0": "1970-01-01T00:00:00.001Z", "stage": "realization"},
        {"t0": "1970-01-01T00:00:00.999Z", "stage": "realization"},
    ]


def test_filter_tracking_edge_cases() -> None:
    from fmu.datamodels.fmu_results import STANDARD_RESULT_IDENTITIES

    from fmu.sumo.explorer.objects._search_context import (
        _ES_FIELD_FOR_KWARG,
        _KWARG_FOR_PATH,
        _TRACKED_SCALAR_PATHS,
    )

    # Every datamodels identity path maps to an Explorer filter kwarg,
    # and every tracked kwarg agrees with its ES field mapping.
    for identities in STANDARD_RESULT_IDENTITIES.values():
        for identity in identities:
            for path in identity.paths + identity.excluded_paths:
                assert path in _KWARG_FOR_PATH
    for kwarg, path in _TRACKED_SCALAR_PATHS.items():
        assert _ES_FIELD_FOR_KWARG[kwarg].removesuffix(".keyword") == path

    with pytest.raises(StandardResultError, match="Unsupported identity path"):
        SearchContext._kwarg_for_identity_path("data.time.t0.value")

    # Multivalued fields (column) do not trigger false scalar conflicts
    table_hit = {
        "_id": "params-1",
        "_source": {
            "class": "table",
            "access": {"asset": {"name": "Drogon"}},
            "fmu": {
                "case": {"uuid": CASE_UUID},
                "ensemble": {"name": "iter-0"},
            },
            "data": {
                "name": "parameters",
                "standard_result": {"name": "parameters"},
            },
        },
    }
    sumo = _FakeSumoClient(
        [{"hits": {"total": {"value": 1}, "hits": [table_hit]}}]
    )
    ens = _make_ensemble(sumo)
    doc = (
        ens.filter(standard_result="parameters", aggregation=False)
        .filter(column="A")
        .filter(column="B")
        .single_standard_result
    )
    assert isinstance(doc, Table)
    # No duplicate class.keyword clause added when cls already set
    assert len(sumo.calls) == 1

    # Preflight checks: reversed False/list, non-scalars, cls, unbounded keys, hidden/has
    sumo = _FakeSumoClient()
    sc = SearchContext(sumo)  # type: ignore[arg-type]
    base = sc.filter(
        uuid=[CASE_UUID],
        ensemble="iter-0",
        standard_result="fluid_contact_surface",
    )
    assert (
        base._id_state.eq["fmu.case.uuid"] == CASE_UUID
    )  # 1-element list pinned

    # Non-scalar dict/tuple does not count as pinned
    with pytest.raises(IncompleteStandardResultQueryError, match="name"):
        _ = base.filter(
            realization=0,
            name={"value": "TOP", "case_insensitive": True},
            fluid_contact="owc",
        ).single_standard_result

    with pytest.raises(
        IncompleteStandardResultQueryError, match="realization"
    ):
        _ = base.filter(
            realization=(0, 1), name="TopVolantis", fluid_contact="owc"
        ).single_standard_result

    # Reversed False -> scalar, list -> scalar, aggregation list, cls=False / cls list
    with pytest.raises(StandardResultError, match="Conflicting"):
        _ = (
            base.filter(realization=False)
            .filter(realization=0, name="TopVolantis", fluid_contact="owc")
            .single_standard_result
        )
    with pytest.raises(StandardResultError, match="Conflicting"):
        _ = (
            base.filter(realization=[1])
            .filter(realization=0, name="TopVolantis", fluid_contact="owc")
            .single_standard_result
        )
    with pytest.raises(StandardResultError, match="incompatible"):
        _ = sc.filter(
            uuid=CASE_UUID,
            ensemble="iter-0",
            standard_result="parameters",
            aggregation=["mean"],
        ).single_standard_result
    with pytest.raises(StandardResultError, match="cls=False"):
        _ = sc.filter(
            uuid=CASE_UUID,
            ensemble="iter-0",
            standard_result="parameters",
            cls=False,
        ).single_standard_result
    with pytest.raises(StandardResultError, match="does not match"):
        _ = sc.filter(
            uuid=CASE_UUID,
            ensemble="iter-0",
            standard_result="parameters",
            cls=["surface", "polygons"],
        ).single_standard_result

    # Unbounded standard_result_keys() requires a pinned case
    with pytest.raises(
        IncompleteStandardResultQueryError, match="pinned case"
    ):
        sc.filter(
            standard_result="fluid_contact_surface"
        ).standard_result_keys()

    # Absent required path (realization=False on field_outline) rejected preflight
    with pytest.raises(StandardResultError, match="incompatible"):
        sc.filter(
            uuid=CASE_UUID,
            ensemble="iter-0",
            realization=False,
            standard_result="field_outline",
        ).standard_result_keys()

    # Non-ASCII digit string must not crash ordinary filter()
    assert sc.filter(realization="²")._id_state.eq == {}

    # Singleton list intersection & deduplicated list promote to eq
    assert (
        base.filter(realization=[0, 1])
        .filter(realization=[1, 2])
        ._id_state.eq["fmu.realization.id"]
        == 1
    )
    assert (
        base.filter(realization=[1, 1])._id_state.eq["fmu.realization.id"] == 1
    )

    # .hidden preserves tracked state
    assert base.hidden._id_state == base._id_state
    assert sumo.calls == []

    # Mutable list snapshot + UUID wire serialization (verified by json.dumps in mock)
    sumo = _FakeSumoClient(
        [
            {"hits": {"hits": [{"_id": "doc-1"}]}},
            {"hits": {"total": {"value": 1}, "hits": [table_hit]}},
        ]
    )
    ids = [0]
    mut_sc = SearchContext(sumo).filter(  # type: ignore[arg-type]
        uuid=UUID(CASE_UUID),
        ensemble="iter-0",
        realization=ids,
        standard_result="field_outline",
    )
    ids[0] = 1
    keys = mut_sc.standard_result_keys()
    assert keys[0]["realization"] == 0
    assert {"terms": {"fmu.realization.id": [0]}} in sumo.calls[0][2]["query"][
        "bool"
    ]["filter"]

    uuid_doc = (
        SearchContext(sumo)
        .filter(  # type: ignore[arg-type]
            uuid=[UUID(CASE_UUID)],
            ensemble="iter-0",
            standard_result="parameters",
        )
        .single_standard_result
    )
    assert isinstance(uuid_doc, Table)


def test_async_parity() -> None:
    async def _run() -> None:
        sumo = _FakeSumoClient(
            [
                # single_standard_result_async
                {
                    "hits": {
                        "total": {"value": 1},
                        "hits": [_make_surface_hit()],
                    }
                },
                # fluid_contacts_async
                {"aggregations": {"agg": {"value": 1}}},
                {
                    "aggregations": {
                        "values": {"buckets": [{"key": "owc", "doc_count": 1}]}
                    }
                },
                # standard_result_keys_async
                {
                    "pit_id": "pit-1",
                    "aggregations": {
                        "composite": {
                            "buckets": [
                                {
                                    "key": {
                                        "name": "TopVolantis",
                                        "fluid_contact": "owc",
                                    },
                                    "doc_count": 1,
                                }
                            ]
                        }
                    },
                },
                # distinct_async
                {
                    "pit_id": "pit-1",
                    "aggregations": {
                        "composite": {
                            "buckets": [
                                {
                                    "key": {
                                        "name": "TopVolantis",
                                        "fluid_contact": "owc",
                                    },
                                    "doc_count": 1,
                                }
                            ]
                        }
                    },
                },
            ]
        )
        real = _make_realization(sumo)
        fcs = real.filter(standard_result="fluid_contact_surface")

        doc = await fcs.filter(
            name="TopVolantis", fluid_contact="owc"
        ).single_standard_result_async
        assert isinstance(doc, Surface)

        assert await fcs.fluid_contacts_async == ["owc"]

        keys = await fcs.standard_result_keys_async()
        assert keys == [
            {
                "standard_result": "fluid_contact_surface",
                "cls": "surface",
                "uuid": CASE_UUID,
                "ensemble": "iter-0",
                "realization": 0,
                "name": "TopVolantis",
                "fluid_contact": "owc",
            }
        ]

        assert await fcs.distinct_async("name", "fluid_contact") == [
            {"name": "TopVolantis", "fluid_contact": "owc"}
        ]

    asyncio.run(_run())
