from __future__ import annotations

import asyncio
import json
import sys
import types
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
COMPONENT_ROOT = ROOT / "custom_components" / "flow_power_ha"

package = types.ModuleType("flow_power_ha")
package.__path__ = [str(COMPONENT_ROOT)]
sys.modules.setdefault("flow_power_ha", package)

from flow_power_ha.pricing import (  # noqa: E402
    calculate_export_price,
    calculate_forecast_prices,
    calculate_import_price,
    quote_export_rate,
    quote_import_rate,
)
from flow_power_ha.const import (  # noqa: E402
    PLAN_4FREE,
    PLAN_FLOW_HOME,
    PLAN_HAPPY_HOUR,
    PLAN_LEGACY_HAPPY_HOUR,
)
from flow_power_ha.flow_power_pricing import (  # noqa: E402
    calculate_flow_power_pea,
    resolve_flow_power_pricing_context,
)
from flow_power_ha.tariff_utils import _dispatch_interval_end  # noqa: E402
from flow_power_ha.flow_power_api import (  # noqa: E402
    FlowPowerAPIClient,
    FlowPowerAPIError,
    merge_price_forecasts,
    probe_api_access,
    probe_residential_nmi,
)
from flow_power_ha.api_clients import AEMOClient  # noqa: E402
from flow_power_ha.export_energy import (  # noqa: E402
    total_increasing_energy_value,
    usage_since_baseline,
)


def test_export_energy_counter_requires_energy_total_increasing_kwh() -> None:
    valid = SimpleNamespace(
        state="125.75",
        attributes={
            "unit_of_measurement": "kWh",
            "device_class": "energy",
            "state_class": "total_increasing",
        },
    )
    invalid = SimpleNamespace(
        state="125.75",
        attributes={
            "unit_of_measurement": "kWh",
            "device_class": "energy",
            "state_class": "measurement",
        },
    )

    assert total_increasing_energy_value(valid) == 125.75
    assert total_increasing_energy_value(invalid) is None


def test_export_energy_usage_is_calculated_from_boundary_baseline() -> None:
    assert usage_since_baseline(125.75, 140.7499) == 14.9999
    assert usage_since_baseline(125.75, 125.5) is None
    assert usage_since_baseline(None, 140.0) is None


class _FakeResponse:
    def __init__(self, payload, status: int = 200) -> None:
        self._payload = payload
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def text(self) -> str:
        return json.dumps(self._payload)

    async def json(self, content_type=None):
        return self._payload


class _FakeSession:
    closed = False

    def __init__(self, payloads: dict[str, object]) -> None:
        self.payloads = payloads
        self.calls: list[tuple[str, dict[str, object] | None, dict[str, str]]] = []

    def post(self, url: str, **kwargs):
        endpoint = url.rsplit("/", 1)[-1]
        self.calls.append(
            (
                endpoint,
                kwargs.get("json"),
                kwargs.get("headers", {}),
            )
        )
        payload = self.payloads[endpoint]
        if isinstance(payload, tuple):
            payload, status = payload
        else:
            status = 200
        return _FakeResponse(payload, status)


class _FakeGetResponse:
    def __init__(self, *, text_payload: str | None = None, json_payload=None, status: int = 200) -> None:
        self._text_payload = text_payload
        self._json_payload = json_payload
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def text(self) -> str:
        return self._text_payload or ""

    async def json(self, content_type=None):
        return self._json_payload


class _FakeAEMOSession:
    closed = False

    def __init__(self) -> None:
        self.urls: list[str] = []

    def get(self, url: str, **kwargs):
        self.urls.append(url)
        if "DispatchIS_Reports" in url:
            return _FakeGetResponse(text_payload="<html>No current ZIP listing</html>")
        return _FakeGetResponse(
            json_payload={
                "ELEC_NEM_SUMMARY": [
                    {
                        "REGIONID": "NSW1",
                        "PRICE": "123.4",
                        "SETTLEMENTDATE": "2026/07/26 11:25:00",
                        "TOTALDEMAND": "7654",
                        "PRICESTATUS": "FIRM",
                    }
                ]
            }
        )


def test_import_price_exposes_network_tou_adjustment() -> None:
    price = calculate_import_price(
        wholesale_cents=20.0,
        base_rate=34.0,
        twap=10.0,
        network_tariff_rate=5.6,
        avg_daily_tariff=1.1,
    )

    assert price["final_cents"] == 47.8
    assert price["network_tou_adjustment"] == 4.5
    assert price["price_without_network_tou_adjustment_cents"] == 43.3
    assert price["price_without_network_tou_adjustment_dollars"] == 0.433


def test_aemo_dispatch_listing_falls_back_when_no_zip_files_are_listed() -> None:
    session = _FakeAEMOSession()
    client = AEMOClient(session)  # type: ignore[arg-type]

    prices, is_new, filename = asyncio.run(client.get_current_prices_with_file())

    assert is_new is False
    assert filename == ""
    assert prices["NSW1"]["price"] == 123.4
    assert prices["NSW1"]["price_cents"] == 12.34
    assert len(session.urls) == 2


def test_pricing_context_uses_raw_wholesale_twap_for_pricing() -> None:
    context = resolve_flow_power_pricing_context(
        options={},
        data={},
        domain_data={
            "flow_power_twap_tracker": SimpleNamespace(twap=8.25),
            "flow_power_account_data": {
                "twap": 21.0,
                "twap_import": 20.5,
                "bpea": 2.3,
                "bpea_import": 2.1,
                "gst_multiplier": 1.2,
            },
        },
    )

    assert context.twap == 8.25
    assert context.twap_source == "dynamic"
    assert context.bpea == 2.1
    assert context.bpea_source == "api"
    assert context.gst_multiplier == 1.2
    assert round(
        calculate_flow_power_pea(
            20.0,
            context,
            tariff_rate=12.0,
            avg_daily_tariff=5.0,
        ),
        2,
    ) == 19.0


def test_import_price_prefers_raw_wholesale_twap_over_portal_account_twap() -> None:
    price = calculate_import_price(
        wholesale_cents=20.0,
        base_rate=34.0,
        twap=8.25,
        network_tariff_rate=12.0,
        avg_daily_tariff=5.0,
        pricing_context=resolve_flow_power_pricing_context(
            options={},
            data={},
            domain_data={
                "flow_power_twap_tracker": SimpleNamespace(twap=8.25),
                "flow_power_account_data": {
                    "twap": 21.0,
                    "twap_import": 20.5,
                    "bpea": 2.3,
                    "bpea_import": 2.1,
                    "gst_multiplier": 1.2,
                },
            },
        ),
    )

    assert price["twap_used"] == 8.25
    assert price["twap_source"] == "dynamic"
    assert price["bpea"] == 2.1
    assert price["gst_multiplier"] == 1.2
    assert round(price["pea"], 2) == 19.0
    assert round(price["final_cents"], 2) == 53.0


def test_pricing_context_uses_override_before_account_twap() -> None:
    context = resolve_flow_power_pricing_context(
        options={"fp_twap_override": 12.34},
        data={},
        domain_data={
            "flow_power_twap_tracker": SimpleNamespace(twap=8.25),
            "flow_power_account_data": {
                "twap_import": 20.5,
                "bpea_import": 2.1,
                "gst_multiplier": 1.1,
            },
        },
    )

    assert context.twap == 12.34
    assert context.twap_source == "override"
    assert context.bpea == 2.1


def test_import_price_uses_api_account_pricing_context() -> None:
    context = resolve_flow_power_pricing_context(
        options={},
        data={},
        domain_data={
            "flow_power_twap_tracker": SimpleNamespace(twap=11.49),
            "flow_power_account_data": {
                "twap": 21.02,
                "twap_import": 21.02,
                "bpea_import": 1.7,
                "gst_multiplier": 1.1,
            },
        },
    )

    price = calculate_import_price(
        wholesale_cents=11.02,
        base_rate=34.0,
        network_tariff_rate=5.85,
        avg_daily_tariff=10.48,
        pricing_context=context,
    )

    assert price["twap_used"] == 11.49
    assert price["twap_source"] == "dynamic"
    assert price["bpea"] == 1.7
    assert price["bpea_source"] == "api"
    assert price["gst_multiplier"] == 1.1
    assert round(price["pea"], 2) == -6.85
    assert price["final_cents"] == 27.15


def test_pricing_context_falls_back_to_general_bpea_when_import_bpea_is_zero() -> None:
    context = resolve_flow_power_pricing_context(
        options={},
        data={},
        domain_data={
            "flow_power_twap_tracker": SimpleNamespace(twap=11.49),
            "flow_power_account_data": {
                "twap": 18.56,
                "twap_import": 18.56,
                "bpea": 2.057245,
                "bpea_import": 0.0,
                "gst_multiplier": 1.1,
            },
        },
    )

    price = calculate_import_price(
        wholesale_cents=7.527,
        base_rate=34.0,
        network_tariff_rate=5.1535,
        avg_daily_tariff=11.1764,
        pricing_context=context,
    )

    assert context.bpea == 2.057245
    assert context.bpea_source == "api"
    assert price["bpea"] == 2.057245
    assert round(price["pea"], 2) == -12.44
    assert price["final_cents"] == 21.56


def test_price_without_network_tou_adjustment_preserves_account_inputs() -> None:
    context = resolve_flow_power_pricing_context(
        options={},
        data={},
        domain_data={
            "flow_power_twap_tracker": SimpleNamespace(twap=11.49),
            "flow_power_account_data": {
                "twap": 18.56,
                "twap_import": 18.56,
                "bpea": 2.057245,
                "bpea_import": 2.057245,
                "gst_multiplier": 1.1,
            },
        },
    )

    price = calculate_import_price(
        wholesale_cents=7.527,
        base_rate=34.0,
        network_tariff_rate=5.1535,
        avg_daily_tariff=11.1764,
        pricing_context=context,
    )

    assert price["network_tou_adjustment"] == -6.0229
    assert price["price_without_network_tou_adjustment_cents"] == 27.58
    assert price["final_cents"] == 21.56
    assert round(
        price["price_without_network_tou_adjustment_cents"]
        - price["final_cents"],
        4,
    ) == 6.02
    assert price["twap_used"] == 11.49
    assert price["bpea"] == 2.057245
    assert price["gst_multiplier"] == 1.1


def test_portal_account_twap_does_not_double_subtract_network_average() -> None:
    context = resolve_flow_power_pricing_context(
        options={},
        data={},
        domain_data={
            "flow_power_twap_tracker": SimpleNamespace(twap=8.42),
            "flow_power_account_data": {
                "twap": 19.50647193287,
                "twap_import": 19.50647193287,
                "bpea": 2.30677,
                "bpea_import": 2.30677,
                "gst_multiplier": 1.1,
            },
        },
    )

    price = calculate_import_price(
        wholesale_cents=11.101,
        base_rate=34.0,
        network_tariff_rate=32.5164,
        avg_daily_tariff=12.1468,
        pricing_context=context,
    )

    assert price["twap_used"] == 8.42
    assert price["twap_source"] == "dynamic"
    assert price["bpea"] == 2.30677
    assert round(price["pea"], 2) == 21.01
    assert price["final_cents"] == 55.01
    assert price["price_without_network_tou_adjustment_cents"] == 34.64


def test_dispatch_interval_end_uses_next_five_minute_boundary() -> None:
    assert _dispatch_interval_end(
        datetime(2026, 5, 27, 10, 0, 5, 123456, tzinfo=timezone.utc)
    ) == datetime(2026, 5, 27, 10, 5, tzinfo=timezone.utc)

    assert _dispatch_interval_end(
        datetime(2026, 5, 27, 10, 0, 0, tzinfo=timezone.utc)
    ) == datetime(2026, 5, 27, 10, 5, tzinfo=timezone.utc)

    assert _dispatch_interval_end(
        datetime(2026, 5, 27, 9, 59, 59, 999999, tzinfo=timezone.utc)
    ) == datetime(2026, 5, 27, 10, 0, tzinfo=timezone.utc)


def test_flowpower_api_client_normalizes_sites_summary_and_prices() -> None:
    session = _FakeSession(
        {
            "GetResidentialSites": {
                "sites": [{"nmi": "4407000000", "networkTariff": "BLNREX2"}]
            },
            "GetResidentialSiteSummary": {
                "LWAP": "16.3",
                "TWAP": "18.7",
                "LWAPImp": 23.6,
                "TWAPImp": 18.7,
                "PEATarget": 0.0,
                "PEATargetImport": 0.0,
                "PEAActual": "-2.4",
                "GST": "1.1",
            },
            "dispatch5mins": {
                "data": [{"timestamp": "2026-06-08T10:00:00+10:00", "price": 123.4}]
            },
            "predispatch30mins": {
                "result": [{"periodDateTime": "2026/06/08 10:30:00", "RRP": 98.0}]
            },
        }
    )
    client = FlowPowerAPIClient("secret-key", session)  # type: ignore[arg-type]

    async def run():
        sites = await client.get_residential_sites()
        summary = await client.get_residential_site_summary("4407000000")
        dispatch = await client.dispatch5mins("nsw")
        forecast = await client.predispatch30mins("nsw")
        return sites, summary, dispatch, forecast

    sites, summary, dispatch, forecast = asyncio.run(run())

    assert sites[0]["nmi"] == "4407000000"
    assert sites[0]["networkTariff"] == "BLNREX2"
    assert summary["source"] == "api"
    assert summary["pea_actual"] == -2.4
    assert summary["bpea"] == 0.0
    assert dispatch[0]["perKwh"] == 12.34
    assert forecast[0]["perKwh"] == 9.8
    assert forecast[0]["duration"] == 30
    assert session.calls[0][0:2] == ("GetResidentialSites", {})
    assert all(call[2]["x-api-key"] == "secret-key" for call in session.calls)


def test_flowpower_api_client_decodes_nested_json_strings() -> None:
    session = _FakeSession(
        {
            "GetResidentialSites": json.dumps(
                {"sites": [{"nmi": "4407000000", "networkTariff": "BLNREX2"}]}
            ),
            "dispatch5mins": json.dumps(
                {"data": [{"timestamp": "2026-06-08T10:00:00+10:00", "price": 123.4}]}
            ),
        }
    )
    client = FlowPowerAPIClient("secret-key", session)  # type: ignore[arg-type]

    async def run():
        sites = await client.get_residential_sites()
        dispatch = await client.dispatch5mins("nsw")
        return sites, dispatch

    sites, dispatch = asyncio.run(run())

    assert sites[0]["nmi"] == "4407000000"
    assert dispatch[0]["perKwh"] == 12.34


def test_flowpower_api_client_normalizes_uppercase_fields_and_infers_timestamps() -> None:
    session = _FakeSession(
        {
            "predispatch30mins": {
                "RESULT": [
                    {"FORECAST_DATETIME": "2026/06/08 10:30", "PRICE": 100.0},
                    {"RRP": 200.0},
                    {"price_mwh": 300.0},
                ]
            }
        }
    )
    client = FlowPowerAPIClient("secret-key", session)  # type: ignore[arg-type]

    forecast = asyncio.run(client.predispatch30mins("nsw"))

    assert [entry["nemTime"] for entry in forecast] == [
        "2026-06-08T10:30:00+00:00",
        "2026-06-08T11:00:00+00:00",
        "2026-06-08T11:30:00+00:00",
    ]
    assert [entry["perKwh"] for entry in forecast] == [10.0, 20.0, 30.0]


def test_flowpower_price_endpoints_can_work_when_site_lookup_fails() -> None:
    session = _FakeSession(
        {
            "GetResidentialSites": ({"error": "site lookup unavailable"}, 500),
            "dispatch5mins": {
                "data": [{"timestamp": "2026-06-08T10:00:00+10:00", "price": 123.4}]
            },
            "predispatch30mins": {
                "result": [{"periodDateTime": "2026/06/08 10:30:00", "RRP": 98.0}]
            },
        }
    )
    client = FlowPowerAPIClient("secret-key", session)  # type: ignore[arg-type]

    async def run():
        try:
            await client.get_residential_sites()
        except FlowPowerAPIError as err:
            site_error = str(err)
        else:
            site_error = None
        dispatch = await client.dispatch5mins("nsw", period=1)
        forecast = await client.predispatch30mins("nsw", period=1)
        return site_error, dispatch, forecast

    site_error, dispatch, forecast = asyncio.run(run())

    assert site_error == "api_status_500"
    assert dispatch[0]["perKwh"] == 12.34
    assert forecast[0]["perKwh"] == 9.8
    assert [call[0] for call in session.calls] == [
        "GetResidentialSites",
        "dispatch5mins",
        "predispatch30mins",
    ]


def test_api_probe_accepts_dispatch_when_site_lookup_fails() -> None:
    session = _FakeSession(
        {
            "GetResidentialSites": ({"error": "site lookup unavailable"}, 500),
            "dispatch5mins": {
                "data": [
                    {
                        "timestamp": "2026-06-08T10:00:00+10:00",
                        "price": 123.4,
                    }
                ]
            },
        }
    )
    client = FlowPowerAPIClient("secret-key", session)  # type: ignore[arg-type]

    result = asyncio.run(probe_api_access(client, "nsw"))

    assert result == {
        "success": True,
        "sites": [],
        "site_lookup_error": "api_status_500",
    }
    assert [call[0] for call in session.calls] == [
        "GetResidentialSites",
        "dispatch5mins",
    ]


def test_manual_nmi_probe_requires_account_summary_access() -> None:
    valid_session = _FakeSession(
        {
            "GetResidentialSiteSummary": {
                "NMI": "4407000000",
                "PEAActual": "-2.4",
            }
        }
    )
    invalid_session = _FakeSession(
        {
            # Some API failures arrive as HTTP 200 error objects. They must not
            # be mistaken for a valid all-null account summary.
            "GetResidentialSiteSummary": {"error": "not found"},
        }
    )

    valid = asyncio.run(
        probe_residential_nmi(
            FlowPowerAPIClient("secret-key", valid_session),  # type: ignore[arg-type]
            "4407000000",
        )
    )
    invalid = asyncio.run(
        probe_residential_nmi(
            FlowPowerAPIClient("secret-key", invalid_session),  # type: ignore[arg-type]
            "bad-nmi",
        )
    )

    assert valid["success"] is True
    assert valid["summary"]["pea_actual"] == -2.4
    assert invalid == {"success": False, "error": "invalid_site"}


def test_merge_price_forecasts_keeps_near_5_minute_slots() -> None:
    merged = merge_price_forecasts(
        [
            {"nemTime": "2026-06-26T06:45:00+10:00", "perKwh": 10.0, "duration": 5},
            {"nemTime": "2026-06-26T06:50:00+10:00", "perKwh": 11.0, "duration": 5},
            {"nemTime": "2026-06-26T06:55:00+10:00", "perKwh": 12.0, "duration": 5},
            {"nemTime": "2026-06-26T07:30:00+10:00", "perKwh": 13.0, "duration": 5},
        ],
        [
            {"nemTime": "2026-06-26T07:30:00+10:00", "perKwh": 99.0, "duration": 30},
            {"nemTime": "2026-06-26T08:00:00+10:00", "perKwh": 88.0, "duration": 30},
        ],
    )

    assert [entry["nemTime"] for entry in merged] == [
        "2026-06-26T06:45:00+10:00",
        "2026-06-26T06:50:00+10:00",
        "2026-06-26T06:55:00+10:00",
        "2026-06-26T07:30:00+10:00",
        "2026-06-26T08:00:00+10:00",
    ]
    assert merged[3]["perKwh"] == 13.0
    assert merged[3]["duration"] == 5


def test_flowpower_api_client_reads_timestamp_price_mappings() -> None:
    session = _FakeSession(
        {
            "predispatch5mins": {
                "data": {
                    "2026-06-23T06:45:00+10:00": 100.0,
                    "2026-06-23T06:50:00+10:00": 110.0,
                    "2026-06-23T06:55:00+10:00": 120.0,
                }
            }
        }
    )
    client = FlowPowerAPIClient("secret-key", session)  # type: ignore[arg-type]

    forecast = asyncio.run(client.predispatch5mins("nsw", period=60))

    assert [entry["nemTime"] for entry in forecast] == [
        "2026-06-23T06:45:00+10:00",
        "2026-06-23T06:50:00+10:00",
        "2026-06-23T06:55:00+10:00",
    ]
    assert [entry["perKwh"] for entry in forecast] == [10.0, 11.0, 12.0]
    assert all(entry["duration"] == 5 for entry in forecast)


def test_forecast_tariff_lookup_uses_interval_start_slot() -> None:
    forecast = calculate_forecast_prices(
        [
            {"nemTime": "2026-06-08T10:00:00+10:00", "perKwh": 10.0, "duration": 30},
            {"nemTime": "2026-06-08T10:30:00+10:00", "perKwh": 10.0, "duration": 30},
        ],
        base_rate=34.0,
        pea_enabled=True,
        twap=10.0,
        tariff_schedule={
            19: 1.5,  # 09:30-10:00
            20: 9.0,  # 10:00-10:30
        },
        avg_daily_tariff=0.0,
    )

    assert forecast[0]["network_tariff_rate"] == 1.5
    assert forecast[1]["network_tariff_rate"] == 9.0


def test_export_price_supports_happy_hour_override() -> None:
    price = calculate_export_price(
        "QLD1",
        current_time=datetime.fromisoformat("2026-06-16T18:00:00+10:00"),
        happy_hour_rate_override=0.5,
    )

    assert price["happy_hour_rate"] == 0.5
    assert price["export_cents"] == 50.0
    assert price["export_dollars"] == 0.5


def test_legacy_happy_hour_keeps_original_window_and_override() -> None:
    before = quote_export_rate(
        plan=PLAN_LEGACY_HAPPY_HOUR,
        region="QLD1",
        current_time=datetime.fromisoformat("2026-08-01T17:29:59+10:00"),
        legacy_override_rate=0.5,
    )
    during = quote_export_rate(
        plan=PLAN_LEGACY_HAPPY_HOUR,
        region="QLD1",
        current_time=datetime.fromisoformat("2026-08-01T17:30:00+10:00"),
        legacy_override_rate=0.5,
    )
    after = quote_export_rate(
        plan=PLAN_LEGACY_HAPPY_HOUR,
        region="QLD1",
        current_time=datetime.fromisoformat("2026-08-01T19:30:00+10:00"),
        legacy_override_rate=0.5,
    )

    assert before.rate == 0.0
    assert during.rate == 50.0
    assert during.is_exact is True
    assert during.cap_status == "not_applicable"
    assert after.rate == 0.0


def test_flow_home_export_is_exact_and_uncapped() -> None:
    quote = quote_export_rate(
        plan=PLAN_FLOW_HOME,
        region="VIC1",
        current_time=datetime.fromisoformat("2026-08-01T03:00:00+10:00"),
    )

    assert quote.rate == 2.0
    assert quote.rate_min == 2.0
    assert quote.rate_max == 2.0
    assert quote.is_exact is True
    assert quote.cap_limit_kwh is None

    unsupported = quote_export_rate(
        plan=PLAN_FLOW_HOME,
        region="TAS1",
        current_time=datetime.fromisoformat("2026-08-01T03:00:00+10:00"),
    )
    assert unsupported.rate == 0.0


def test_happy_hour_unknown_cap_uses_guaranteed_lower_tier() -> None:
    quote = quote_export_rate(
        plan=PLAN_HAPPY_HOUR,
        region="QLD1",
        current_time=datetime.fromisoformat("2026-08-01T21:29:59+10:00"),
    )

    assert quote.rate == 10.0
    assert quote.rate_min == 10.0
    assert quote.rate_max == 35.0
    assert quote.is_exact is False
    assert quote.cap_limit_kwh == 15.0
    assert quote.cap_used_kwh is None
    assert quote.cap_remaining_kwh is None
    assert quote.cap_status == "unknown"

    ended = quote_export_rate(
        plan=PLAN_HAPPY_HOUR,
        region="QLD1",
        current_time=datetime.fromisoformat("2026-08-01T21:30:00+10:00"),
    )
    assert ended.rate == 0.0
    assert ended.is_exact is True
    assert ended.cap_status == "not_active"


def test_happy_hour_known_usage_switches_at_exact_cap() -> None:
    before_cap = quote_export_rate(
        plan=PLAN_HAPPY_HOUR,
        region="VIC1",
        current_time=datetime.fromisoformat("2026-08-01T18:00:00+10:00"),
        exported_this_window_kwh=14.999,
    )
    at_cap = quote_export_rate(
        plan=PLAN_HAPPY_HOUR,
        region="VIC1",
        current_time=datetime.fromisoformat("2026-08-01T18:00:00+10:00"),
        exported_this_window_kwh=15.0,
    )

    assert before_cap.rate == 30.0
    assert before_cap.cap_remaining_kwh == 0.001
    assert at_cap.rate == 10.0
    assert at_cap.cap_remaining_kwh == 0.0
    assert at_cap.is_exact is True


def test_4free_import_unknown_cap_is_conservative() -> None:
    quote = quote_import_rate(
        plan=PLAN_4FREE,
        region="NSW1",
        gross_rate=41.36,
        current_time=datetime.fromisoformat("2026-08-01T11:00:00+10:00"),
    )

    assert quote.rate == 41.36
    assert quote.rate_min == 0.0
    assert quote.rate_max == 41.36
    assert quote.is_exact is False
    assert quote.cap_limit_kwh == 8.0
    assert quote.cap_used_kwh is None
    assert quote.cap_remaining_kwh is None
    assert quote.cap_status == "unknown"


def test_4free_import_allowance_resets_each_hour_and_ends_at_3pm() -> None:
    eligible = quote_import_rate(
        plan=PLAN_4FREE,
        region="SA1",
        gross_rate=40.0,
        current_time=datetime.fromisoformat("2026-08-01T12:00:00+09:30"),
        imported_this_hour_kwh=7.999,
    )
    exhausted = quote_import_rate(
        plan=PLAN_4FREE,
        region="SA1",
        gross_rate=40.0,
        current_time=datetime.fromisoformat("2026-08-01T12:59:59+09:30"),
        imported_this_hour_kwh=8.0,
    )
    ended = quote_import_rate(
        plan=PLAN_4FREE,
        region="SA1",
        gross_rate=40.0,
        current_time=datetime.fromisoformat("2026-08-01T15:00:00+09:30"),
        imported_this_hour_kwh=0.0,
    )

    assert eligible.rate == 0.0
    assert eligible.cap_remaining_kwh == 0.001
    assert exhausted.rate == 40.0
    assert exhausted.cap_remaining_kwh == 0.0
    assert ended.rate == 40.0
    assert ended.cap_status == "not_active"


def test_4free_export_unknown_and_known_cap_rates() -> None:
    unknown = quote_export_rate(
        plan=PLAN_4FREE,
        region="VIC1",
        current_time=datetime.fromisoformat("2026-08-01T17:30:00+10:00"),
    )
    premium = quote_export_rate(
        plan=PLAN_4FREE,
        region="QLD1",
        current_time=datetime.fromisoformat("2026-08-01T18:00:00+10:00"),
        exported_this_window_kwh=4.0,
    )
    lower = quote_export_rate(
        plan=PLAN_4FREE,
        region="QLD1",
        current_time=datetime.fromisoformat("2026-08-01T18:00:00+10:00"),
        exported_this_window_kwh=15.0,
    )

    assert (unknown.rate, unknown.rate_min, unknown.rate_max) == (2.0, 2.0, 17.0)
    assert premium.rate == 20.0
    assert lower.rate == 5.0


def test_4free_forecast_keeps_conservative_state_and_range() -> None:
    forecast = calculate_forecast_prices(
        [
            {
                "nemTime": "2026-08-01T11:30:00+10:00",
                "perKwh": 10.0,
                "duration": 30,
            }
        ],
        base_rate=34.0,
        pea_enabled=False,
        plan=PLAN_4FREE,
        region="QLD1",
    )

    assert forecast[0]["price_cents"] == 34.0
    assert forecast[0]["rate_min_cents"] == 0.0
    assert forecast[0]["rate_max_cents"] == 34.0
    assert forecast[0]["rate_is_exact"] is False
    assert forecast[0]["cap_status"] == "unknown"


def test_plan_forecast_skips_period_without_a_usable_timestamp() -> None:
    forecast = calculate_forecast_prices(
        [{"nemTime": "not-a-time", "perKwh": 10.0, "duration": 30}],
        base_rate=34.0,
        pea_enabled=False,
        plan=PLAN_4FREE,
        region="QLD1",
    )

    assert forecast == []


def test_config_flow_and_coordinator_wire_kwatch_api_paths() -> None:
    config_flow_source = (COMPONENT_ROOT / "config_flow.py").read_text()
    coordinator_source = (COMPONENT_ROOT / "coordinator.py").read_text()
    sensor_source = (COMPONENT_ROOT / "sensor.py").read_text()

    assert "validate_flowpower_api_key" in config_flow_source
    assert "return await probe_api_access(client, api_region)" in config_flow_source
    assert "validate_flowpower_nmi" in config_flow_source
    assert "async_step_flowpower_nmi" in config_flow_source
    assert "probe_residential_nmi" in config_flow_source
    assert "async_step_flowpower_site" in config_flow_source
    assert "async_step_flowpower_site_options" in config_flow_source
    assert "FlowPowerAPIClient(self.fp_api_key" in coordinator_source
    assert "dispatch5mins(api_region, period=60)" in coordinator_source
    assert "predispatch30mins(\n                api_region,\n                period=1," in coordinator_source
    assert "predispatch5mins(" in coordinator_source
    assert "merge_price_forecasts(forecast_5, forecast_30)" in coordinator_source
    assert "get_residential_site_summary" in coordinator_source
    assert "resolve_flow_power_pricing_context" in coordinator_source
    assert "pricing_context=pricing_context" in coordinator_source
    assert "def _publish_manual_data_update" in coordinator_source
    assert "self.async_update_listeners()" in coordinator_source
    assert "self._publish_manual_data_update(data)" in coordinator_source
    assert "CONF_FLOWPOWER_API_KEY" in sensor_source
    assert "CONF_FLOWPOWER_NMI" in sensor_source


def test_legacy_portal_transport_is_removed_and_migrated() -> None:
    api_clients_source = (COMPONENT_ROOT / "api_clients.py").read_text()
    config_source = (COMPONENT_ROOT / "config_flow.py").read_text()
    coordinator_source = (COMPONENT_ROOT / "coordinator.py").read_text()
    init_source = (COMPONENT_ROOT / "__init__.py").read_text()

    for forbidden in (
        "FlowPowerPortalClient",
        "_pending_fp_client",
        "b2clogin.com",
        "/report/get",
        "Account/KeepAlive",
    ):
        assert forbidden not in api_clients_source
        assert forbidden not in config_source
        assert forbidden not in coordinator_source

    assert "VERSION = 4" in config_source
    assert "if config_entry.version == 2:" in init_source
    assert "if config_entry.version == 3:" in init_source
    assert "new_data[CONF_PLAN] = PLAN_LEGACY_HAPPY_HOUR" in init_source
    assert 'values.pop("flowpower_email", None)' in init_source
    assert 'values.pop("flowpower_password", None)' in init_source
    assert 'f"{DOMAIN}.fp_session"' in init_source
    assert "web_data_api_required" in init_source
    assert "flow_power_account_data" in coordinator_source


def test_current_plan_selection_is_wired_without_exposing_legacy_to_new_entries() -> None:
    config_source = (COMPONENT_ROOT / "config_flow.py").read_text()
    coordinator_source = (COMPONENT_ROOT / "coordinator.py").read_text()
    sensor_source = (COMPONENT_ROOT / "sensor.py").read_text()

    assert "async def async_step_plan" in config_source
    assert "for plan in CURRENT_PLAN_OPTIONS" in config_source
    assert "self.plan = config.get(CONF_PLAN, PLAN_LEGACY_HAPPY_HOUR)" in coordinator_source
    assert "data[\"import_price\"] = self._calculate_import_price" in coordinator_source
    assert "plan=self.plan" in coordinator_source
    assert '"forecast_rate_ranges"' in sensor_source


def test_happy_hour_plus_uses_published_premium_rates_with_same_cap() -> None:
    from flow_power_ha.const import (
        CAPPED_EXPORT_PLANS,
        CURRENT_PLAN_OPTIONS,
        PLAN_HAPPY_HOUR_PLUS,
    )

    assert PLAN_HAPPY_HOUR_PLUS in CURRENT_PLAN_OPTIONS
    assert PLAN_HAPPY_HOUR_PLUS in CAPPED_EXPORT_PLANS

    expected = {"NSW1": 40.0, "SA1": 40.0, "QLD1": 35.0, "VIC1": 35.0, "TAS1": 0.0}
    for region, premium in expected.items():
        before_cap = quote_export_rate(
            plan=PLAN_HAPPY_HOUR_PLUS,
            region=region,
            current_time=datetime.fromisoformat("2026-12-01T18:00:00+10:00"),
            timezone="Australia/Brisbane",
            exported_this_window_kwh=14.999,
        )
        assert before_cap.rate == premium, region
        assert before_cap.cap_limit_kwh == 15.0

    at_cap = quote_export_rate(
        plan=PLAN_HAPPY_HOUR_PLUS,
        region="NSW1",
        current_time=datetime.fromisoformat("2026-12-01T21:00:00+11:00"),
        exported_this_window_kwh=15.0,
    )
    assert at_cap.rate == 10.0
    assert at_cap.cap_status == "known"

    unknown = quote_export_rate(
        plan=PLAN_HAPPY_HOUR_PLUS,
        region="NSW1",
        current_time=datetime.fromisoformat("2026-12-01T17:30:00+11:00"),
    )
    assert unknown.rate == 10.0
    assert unknown.rate_max == 40.0
    assert unknown.cap_status == "unknown"

    outside = quote_export_rate(
        plan=PLAN_HAPPY_HOUR_PLUS,
        region="NSW1",
        current_time=datetime.fromisoformat("2026-12-01T21:30:00+11:00"),
    )
    assert outside.rate == 0.0
    assert outside.cap_status == "not_active"

    # Existing Happy Hour entries keep their original premium.
    legacy_plan = quote_export_rate(
        plan=PLAN_HAPPY_HOUR,
        region="NSW1",
        current_time=datetime.fromisoformat("2026-12-01T18:00:00+11:00"),
        exported_this_window_kwh=0.0,
    )
    assert legacy_plan.rate == 35.0


def test_happy_hour_plus_is_wired_into_plan_selection_and_windows() -> None:
    config_source = (COMPONENT_ROOT / "config_flow.py").read_text()
    coordinator_source = (COMPONENT_ROOT / "coordinator.py").read_text()

    assert 'PLAN_HAPPY_HOUR_PLUS: "Happy Hour Plus"' in config_source
    assert coordinator_source.count("self.plan in CAPPED_EXPORT_PLANS") == 2
