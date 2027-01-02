"""Tests for the Parcello integration."""

import base64
from datetime import datetime, timedelta
import json
import re

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.parcello.const import (
    API_URL,
    CONF_DELIVERED_DAYS,
    CONF_SCAN_INTERVAL,
    CONF_TOKEN,
    CONF_USER_ID,
    DOMAIN,
    EVENT_STATUS_CHANGED,
)
from custom_components.parcello.diagnostics import async_get_config_entry_diagnostics
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

EMAIL = "max@example.com"
PASSWORD = "geheim"
USER_ID = "u1"
TOKEN = "token1"
NOW = datetime.fromisoformat("2026-01-01T06:00:00+00:00")
PARCELS_URL = f"{API_URL}/user/{USER_ID}/parcels-without-crawling"
SINGLE_PARCEL_URL = re.compile(rf"/user/{USER_ID}/parcel/")
ADDRESSES_URL = f"{API_URL}/user/{USER_ID}/addresses"
ADDRESSES = [
    {"id": "u1_a1", "name": "Büro", "isFavourite": False, "is_own": 1},
    {"id": "u1_a2", "name": "Zuhause", "isFavourite": True, "is_own": 1},
]
LOGIN_URL = (
    f"{API_URL}/login/mail/" + base64.b64encode(f"{EMAIL}:{PASSWORD}".encode()).decode()
)


def _ts(hours: float) -> int:
    """Return seconds since the epoch, hours after NOW."""
    return int((NOW + timedelta(hours=hours)).timestamp())


def _parcel(parcel_id: str = "u1_p1", **fields) -> dict:
    return {
        "id": parcel_id,
        "trackingid": f"TN{parcel_id}",
        "name": "Schuhe",
        "carrier": "DHL",
        "currentState": 1,
        "is_outgoing": 0,
        "prophesy_range": {"start": _ts(4), "end": _ts(6)},
        "path": json.dumps(
            [
                {
                    "code": "CODE_IN_TRANSIT",
                    "msg": "Im Paketzentrum",
                    "date": _ts(-2),
                    "location": {"name": "Köln"},
                }
            ]
        ),
        **fields,
    }


@pytest.fixture(autouse=True)
def _freeze_time(freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to(NOW)


async def _setup(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    parcels: list[dict] | None = None,
    **options,
) -> MockConfigEntry:
    aioclient_mock.get(PARCELS_URL, json=[_parcel()] if parcels is None else parcels)
    aioclient_mock.get(ADDRESSES_URL, json=ADDRESSES)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=EMAIL,
        unique_id=USER_ID,
        data={CONF_EMAIL: EMAIL, CONF_USER_ID: USER_ID, CONF_TOKEN: TOKEN},
        options=options,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _update(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    parcels: list[dict] | None = None,
    **kwargs,
) -> None:
    """Answer the next update with other parcels."""
    aioclient_mock.clear_requests()
    if parcels is not None:
        kwargs["json"] = parcels
    aioclient_mock.get(PARCELS_URL, **kwargs)
    aioclient_mock.get(SINGLE_PARCEL_URL, status=500)
    freezer.tick(timedelta(minutes=15))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_config_flow(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The user flow logs in and stores the token, not the password."""
    aioclient_mock.post(
        LOGIN_URL, json={"status": 200, "userid": USER_ID, "apiKey": TOKEN}
    )
    aioclient_mock.get(PARCELS_URL, json=[])
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: f" {EMAIL} ", CONF_PASSWORD: PASSWORD}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == EMAIL
    assert result["data"] == {
        CONF_EMAIL: EMAIL,
        CONF_USER_ID: USER_ID,
        CONF_TOKEN: TOKEN,
    }
    assert result["result"].unique_id == USER_ID


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"json": {"status": 401, "userid": None, "apiKey": None}}, "invalid_auth"),
        ({"status": 500}, "cannot_connect"),
    ],
)
async def test_config_flow_errors(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, kwargs: dict, error: str
) -> None:
    """A failed login shows an error and keeps the email."""
    aioclient_mock.post(LOGIN_URL, **kwargs)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}


async def test_config_flow_already_configured(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """An account can only be set up once."""
    await _setup(hass, aioclient_mock)
    aioclient_mock.post(
        LOGIN_URL, json={"status": 200, "userid": USER_ID, "apiKey": "other"}
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_rejected_token_starts_reauth(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """HTTP 401 asks for the password, a new login stores the new token."""
    entry = await _setup(hass, aioclient_mock)
    await _update(hass, aioclient_mock, freezer, status=401)
    flows = hass.config_entries.flow.async_progress()
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]

    aioclient_mock.post(
        LOGIN_URL, json={"status": 200, "userid": USER_ID, "apiKey": "token2"}
    )
    aioclient_mock.get(PARCELS_URL, json=[_parcel()])
    result = await hass.config_entries.flow.async_configure(
        flows[0]["flow_id"], {CONF_PASSWORD: PASSWORD}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_TOKEN] == "token2"


async def test_reauth_other_account(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The reauth flow does not switch to another account."""
    entry = await _setup(hass, aioclient_mock)
    aioclient_mock.post(
        LOGIN_URL, json={"status": 200, "userid": "u2", "apiKey": "token2"}
    )
    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: PASSWORD}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert entry.data[CONF_TOKEN] == TOKEN


def _mock_login(
    aioclient_mock: AiohttpClientMocker, email: str, user_id: str = USER_ID
) -> None:
    credentials = base64.b64encode(f"{email}:{PASSWORD}".encode()).decode()
    aioclient_mock.post(
        f"{API_URL}/login/mail/{credentials}",
        json={"status": 200, "userid": user_id, "apiKey": "token2"},
    )


async def test_reauth_reloads_once(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A loaded entry is reloaded by its update listener only."""
    entry = await _setup(hass, aioclient_mock)
    _mock_login(aioclient_mock, EMAIL)
    result = await entry.start_reauth_flow(hass)
    requests = len(aioclient_mock.mock_calls)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: PASSWORD}
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_TOKEN] == "token2"
    assert entry.state is ConfigEntryState.LOADED
    # The login and one update after the reload.
    assert len(aioclient_mock.mock_calls) - requests == 2
    assert "update listener" not in caplog.text


@pytest.mark.parametrize(
    ("title", "new_title"), [(EMAIL, "neu@example.com"), ("Familie", "Familie")]
)
async def test_reconfigure(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    title: str,
    new_title: str,
) -> None:
    """The email address of the account can be changed."""
    entry = await _setup(hass, aioclient_mock)
    hass.config_entries.async_update_entry(entry, title=title)
    await hass.async_block_till_done()
    _mock_login(aioclient_mock, "neu@example.com")
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: " neu@example.com ", CONF_PASSWORD: PASSWORD}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.title == new_title
    assert entry.data == {
        CONF_EMAIL: "neu@example.com",
        CONF_USER_ID: USER_ID,
        CONF_TOKEN: "token2",
    }
    assert entry.state is ConfigEntryState.LOADED


async def test_reconfigure_other_account(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Another account does not replace the configured one."""
    entry = await _setup(hass, aioclient_mock)
    _mock_login(aioclient_mock, "neu@example.com", "u2")
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: "neu@example.com", CONF_PASSWORD: PASSWORD}
    )
    assert result["reason"] == "wrong_account"
    assert entry.data[CONF_TOKEN] == TOKEN


async def test_options_flow(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The options are stored as integers."""
    entry = await _setup(hass, aioclient_mock)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SCAN_INTERVAL: 30.0, CONF_DELIVERED_DAYS: 0.0}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {CONF_SCAN_INTERVAL: 30, CONF_DELIVERED_DAYS: 0}
    assert entry.runtime_data.update_interval == timedelta(minutes=30)


async def test_setup_retry(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The entry is retried if Parcello cannot be reached."""
    aioclient_mock.get(PARCELS_URL, status=503)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=USER_ID,
        data={CONF_EMAIL: EMAIL, CONF_USER_ID: USER_ID, CONF_TOKEN: TOKEN},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_sensors(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The account sensors only count incoming parcels on their way."""
    await _setup(
        hass,
        aioclient_mock,
        [
            _parcel(),
            _parcel(
                "u1_p2",
                name="Buch",
                prophesy_range={"start": _ts(1), "end": _ts(2)},
                path=[{"code": "CODE_OUT_FOR_DELIVERY", "msg": "Im Auto"}],
            ),
            _parcel("u1_p3", name="Retoure", is_outgoing=1),
            _parcel("u1_p4", name="Alt", currentState=0, path=[]),
        ],
    )
    state = hass.states.get("sensor.parcello_expected_parcels")
    assert state.state == "2"
    assert [parcel["name"] for parcel in state.attributes["parcels"]] == [
        "Buch",
        "Schuhe",
    ]
    state = hass.states.get("sensor.parcello_out_for_delivery")
    assert state.state == "1"
    assert state.attributes["parcels"][0]["tracking_id"] == "TNu1_p2"
    state = hass.states.get("sensor.parcello_next_delivery")
    assert dt_util.parse_datetime(state.state) == NOW + timedelta(hours=1)
    assert state.attributes["name"] == "Buch"

    state = hass.states.get("sensor.parcello_schuhe")
    assert state.state == "in_transit"
    assert state.attributes["tracking_id"] == "TNu1_p1"
    assert state.attributes["carrier"] == "DHL"
    assert state.attributes["last_event"] == "Im Paketzentrum"
    assert state.attributes["last_event_location"] == "Köln"
    assert state.attributes["delivery_start"] == (NOW + timedelta(hours=4)).isoformat()
    assert hass.states.get("sensor.parcello_buch").state == "out_for_delivery"
    assert hass.states.get("sensor.parcello_retoure").attributes["outgoing"] is True
    # Delivered without a time: kept, nothing tells how old it is.
    assert hass.states.get("sensor.parcello_alt").state == "delivered"


async def test_deliveries_today(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Parcels count by the local day of their window or when on their way."""
    await hass.config.async_set_time_zone("Europe/Berlin")  # NOW is 07:00 there
    await _setup(
        hass,
        aioclient_mock,
        [
            _parcel("u1_p1", name="Heute"),
            # 23:30 to 00:30
            _parcel(
                "u1_p2",
                name="Nachts",
                prophesy_range={"start": _ts(16.5), "end": _ts(17.5)},
            ),
            # From 00:30 tomorrow, still today in UTC
            _parcel("u1_p3", name="Morgen", prophesy_range={"start": _ts(17.5)}),
            _parcel(
                "u1_p4",
                name="Im Auto",
                prophesy_range={},
                path=[{"code": "CODE_OUT_FOR_DELIVERY"}],
            ),
            _parcel("u1_p5", name="Unbekannt", prophesy_range={}),
            _parcel("u1_p6", name="Zugestellt", currentState=0),
        ],
    )
    state = hass.states.get("sensor.parcello_deliveries_today")
    assert state.state == "3"
    assert [parcel["name"] for parcel in state.attributes["parcels"]] == [
        "Heute",
        "Nachts",
        "Im Auto",
    ]


async def test_no_parcels(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Without parcels the account sensors still exist."""
    await _setup(hass, aioclient_mock, [])
    assert hass.states.get("sensor.parcello_expected_parcels").state == "0"
    assert hass.states.get("sensor.parcello_next_delivery").state == "unknown"
    assert hass.states.get("calendar.parcello_deliveries").state == "off"


async def test_parcels_come_and_go(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """New parcels get a sensor, deleted ones lose theirs."""
    await _setup(hass, aioclient_mock)
    assert hass.states.get("sensor.parcello_schuhe")

    await _update(
        hass, aioclient_mock, freezer, [_parcel(), _parcel("u1_p2", name="Buch")]
    )
    assert hass.states.get("sensor.parcello_buch").state == "in_transit"

    await _update(hass, aioclient_mock, freezer, [_parcel("u1_p2", name="Buch")])
    assert hass.states.get("sensor.parcello_schuhe") is None
    assert entity_registry.async_get("sensor.parcello_schuhe") is None
    assert hass.states.get("sensor.parcello_buch")


async def test_stale_entities_removed_on_setup(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    entity_registry: er.EntityRegistry,
) -> None:
    """Parcels deleted while Home Assistant was stopped lose their sensor."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=USER_ID,
        data={CONF_EMAIL: EMAIL, CONF_USER_ID: USER_ID, CONF_TOKEN: TOKEN},
    )
    entry.add_to_hass(hass)
    entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_parcel_gone",
        config_entry=entry,
        suggested_object_id="parcello_gone",
    )
    aioclient_mock.get(PARCELS_URL, json=[_parcel()])
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entity_registry.async_get("sensor.parcello_gone") is None
    assert entity_registry.async_get("sensor.parcello_schuhe")


async def test_delivered_parcels_removed_after_days(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Delivered parcels keep their sensor for the configured days."""
    delivered = _parcel(
        currentState=0,
        path=[{"code": "CODE_DELIVERED", "msg": "Zugestellt", "date": _ts(-1)}],
    )
    await _setup(hass, aioclient_mock, [delivered], **{CONF_DELIVERED_DAYS: 2})
    assert hass.states.get("sensor.parcello_schuhe").state == "delivered"

    freezer.tick(timedelta(days=2))
    await _update(hass, aioclient_mock, freezer, [delivered])
    assert hass.states.get("sensor.parcello_schuhe") is None


async def test_delivered_parcels_hidden(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """With 0 days delivered parcels have no sensor at all."""
    await _setup(
        hass,
        aioclient_mock,
        [_parcel(currentState=0), _parcel("u1_p2", name="Buch")],
        **{CONF_DELIVERED_DAYS: 0},
    )
    assert hass.states.get("sensor.parcello_schuhe") is None
    assert hass.states.get("sensor.parcello_buch")


async def test_status_changed_event(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A changed status fires an event, the first update does not."""
    events = async_capture_events(hass, EVENT_STATUS_CHANGED)
    entry = await _setup(hass, aioclient_mock)
    assert events == []

    await _update(
        hass,
        aioclient_mock,
        freezer,
        [
            _parcel(path=[{"code": "CODE_OUT_FOR_DELIVERY", "msg": "Im Auto"}]),
            _parcel("u1_p2", name="Buch"),
        ],
    )
    assert [event.data["status"] for event in events] == [
        "out_for_delivery",
        "in_transit",
    ]
    assert events[0].data == {
        "config_entry_id": entry.entry_id,
        "parcel_id": "u1_p1",
        "tracking_id": "TNu1_p1",
        "name": "Schuhe",
        "carrier": "DHL",
        "old_status": "in_transit",
        "status": "out_for_delivery",
        "outgoing": False,
        "last_event": {
            "code": "CODE_OUT_FOR_DELIVERY",
            "message": "Im Auto",
            "timestamp": None,
            "location": None,
        },
    }
    assert events[1].data["old_status"] is None

    await _update(
        hass,
        aioclient_mock,
        freezer,
        [
            _parcel(path=[{"code": "CODE_OUT_FOR_DELIVERY", "msg": "Im Auto"}]),
            _parcel("u1_p2", name="Buch"),
        ],
    )
    assert len(events) == 2


async def test_parcel_not_tracked_yet(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A parcel the server did not track yet is requested on its own."""
    aioclient_mock.get(
        f"{API_URL}/user/{USER_ID}/parcel/u1_p1",
        json=_parcel(path=[{"code": "CODE_OUT_FOR_DELIVERY", "msg": "Im Auto"}]),
    )
    await _setup(hass, aioclient_mock, [_parcel(currentState=4)])
    assert hass.states.get("sensor.parcello_schuhe").state == "out_for_delivery"


async def test_loading_does_not_repeat_events(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A parcel being tracked again keeps its status for the events."""
    events = async_capture_events(hass, EVENT_STATUS_CHANGED)
    out_for_delivery = _parcel(path=[{"code": "CODE_OUT_FOR_DELIVERY"}])
    await _setup(hass, aioclient_mock, [out_for_delivery])

    # Its single update fails, the status stays "loading".
    await _update(hass, aioclient_mock, freezer, [_parcel(currentState=4)])
    assert hass.states.get("sensor.parcello_schuhe").state == "loading"
    await _update(hass, aioclient_mock, freezer, [out_for_delivery])
    assert events == []

    await _update(hass, aioclient_mock, freezer, [_parcel(currentState=4)])
    await _update(hass, aioclient_mock, freezer, [_parcel(currentState=0)])
    assert [(event.data["old_status"], event.data["status"]) for event in events] == [
        ("out_for_delivery", "delivered")
    ]


async def test_new_loading_parcel_fires_events(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A new parcel is reported while loading and with its first status."""
    events = async_capture_events(hass, EVENT_STATUS_CHANGED)
    await _setup(hass, aioclient_mock, [])
    await _update(hass, aioclient_mock, freezer, [_parcel(currentState=4)])
    await _update(hass, aioclient_mock, freezer, [_parcel()])
    assert [(event.data["old_status"], event.data["status"]) for event in events] == [
        (None, "loading"),
        ("loading", "in_transit"),
    ]


async def test_single_updates_take_turns(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Parcels that stay untracked do not keep others from being requested."""
    parcels = [_parcel(f"u1_p{number}", currentState=4) for number in range(7)]
    aioclient_mock.get(SINGLE_PARCEL_URL, status=500)
    await _setup(hass, aioclient_mock, parcels)
    await _update(hass, aioclient_mock, freezer, parcels)
    requested = [
        call[1].path.rsplit("/", 1)[1]
        for call in aioclient_mock.mock_calls
        if "/parcel/" in call[1].path
    ]
    assert requested[:2] == ["u1_p5", "u1_p6"]
    assert len(requested) == 5


async def test_single_update_failure(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A failing single update keeps the parcel from the list."""
    aioclient_mock.get(f"{API_URL}/user/{USER_ID}/parcel/u1_p1", status=500)
    await _setup(hass, aioclient_mock, [_parcel(currentState=4), "broken"])
    assert hass.states.get("sensor.parcello_schuhe").state == "loading"


async def test_update_failure_keeps_entities(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A failed update marks the entities unavailable but keeps them."""
    await _setup(hass, aioclient_mock)
    await _update(hass, aioclient_mock, freezer, status=500)
    assert hass.states.get("sensor.parcello_schuhe").state == "unavailable"
    await _update(hass, aioclient_mock, freezer, [_parcel()])
    assert hass.states.get("sensor.parcello_schuhe").state == "in_transit"


async def test_calendar(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The calendar shows the delivery windows of the expected parcels."""
    await _setup(
        hass,
        aioclient_mock,
        [
            _parcel(),
            _parcel("u1_p2", name="Ohne Prognose", prophesy_range={}),
            _parcel("u1_p3", name="Zugestellt", currentState=0),
        ],
    )
    state = hass.states.get("calendar.parcello_deliveries")
    assert state.state == "off"
    assert state.attributes["message"] == "Schuhe"

    result = await hass.services.async_call(
        "calendar",
        "get_events",
        {
            "entity_id": "calendar.parcello_deliveries",
            "start_date_time": NOW.isoformat(),
            "duration": {"days": 1},
        },
        blocking=True,
        return_response=True,
    )
    events = result["calendar.parcello_deliveries"]["events"]
    assert len(events) == 1
    assert events[0]["summary"] == "Schuhe"
    assert events[0]["description"] == "DHL\nTNu1_p1\nIm Paketzentrum"
    assert dt_util.parse_datetime(events[0]["start"]) == NOW + timedelta(hours=4)
    assert dt_util.parse_datetime(events[0]["end"]) == NOW + timedelta(hours=6)


async def test_get_parcels(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The service returns all parcels with their history."""
    entry = await _setup(
        hass,
        aioclient_mock,
        [_parcel(), _parcel("u1_p2", name="Alt", currentState=0, prophesy_range={})],
        **{CONF_DELIVERED_DAYS: 0},
    )
    requests = len(aioclient_mock.mock_calls)
    result = await hass.services.async_call(
        DOMAIN, "get_parcels", {}, blocking=True, return_response=True
    )
    assert len(aioclient_mock.mock_calls) == requests
    first, second = result["parcels"]
    assert first == {
        "config_entry_id": entry.entry_id,
        "parcel_id": "u1_p1",
        "tracking_id": "TNu1_p1",
        "name": "Schuhe",
        "carrier": "DHL",
        "status": "in_transit",
        "outgoing": False,
        "pickup": False,
        "rescheduled": False,
        "delivery_start": (NOW + timedelta(hours=4)).isoformat(),
        "delivery_end": (NOW + timedelta(hours=6)).isoformat(),
        "tracking_url": None,
        "events": [
            {
                "code": "CODE_IN_TRANSIT",
                "message": "Im Paketzentrum",
                "timestamp": (NOW - timedelta(hours=2)).isoformat(),
                "location": "Köln",
            }
        ],
    }
    assert second["status"] == "delivered"
    assert second["delivery_start"] is None


async def test_add_parcel(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The service adds a parcel, detects the carrier and tracks it."""
    await _setup(hass, aioclient_mock, [])
    aioclient_mock.get(f"{API_URL}/info/identifyTracking/MTIz", json={"carrier": "UPS"})
    aioclient_mock.post(f"{API_URL}/user/{USER_ID}/add/parcel", json={})
    aioclient_mock.get(
        re.compile(rf"/user/{USER_ID}/parcel/{USER_ID}_p\d+\?"),
        json=_parcel(name="Neu"),
    )
    result = await hass.services.async_call(
        DOMAIN,
        "add_parcel",
        {"tracking_id": " 123 ", "name": "Neu"},
        blocking=True,
        return_response=True,
    )
    assert result["carrier"] == "UPS"
    assert result["parcel_id"].startswith(f"{USER_ID}_p")
    add_calls = [
        call
        for call in aioclient_mock.mock_calls
        if call[1].path.endswith("/add/parcel")
    ]
    assert add_calls[0][2]["newParcel"]["trackingid"] == "123"
    assert add_calls[0][2]["newParcel"]["carrier"] == "UPS"
    # The default address, as in the app (the server reports "no address"
    # otherwise).
    assert add_calls[0][2]["newParcel"]["assigned_address"] == ADDRESSES[1]
    assert any(
        call[1].path.endswith(result["parcel_id"]) for call in aioclient_mock.mock_calls
    )


async def test_add_parcel_already_tracked(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A tracked parcel is reported as such."""
    await _setup(hass, aioclient_mock, [])
    aioclient_mock.post(f"{API_URL}/user/{USER_ID}/add/parcel", status=409)
    with pytest.raises(ServiceValidationError) as exc_info:
        await hass.services.async_call(
            DOMAIN,
            "add_parcel",
            {"tracking_id": "123", "carrier": "DHL"},
            blocking=True,
        )
    assert exc_info.value.translation_key == "already_tracked"


async def test_add_parcel_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """API errors are raised as Home Assistant errors."""
    await _setup(hass, aioclient_mock, [])
    aioclient_mock.post(f"{API_URL}/user/{USER_ID}/add/parcel", status=500)
    with pytest.raises(HomeAssistantError) as exc_info:
        await hass.services.async_call(
            DOMAIN,
            "add_parcel",
            {"tracking_id": "123", "carrier": "DHL"},
            blocking=True,
        )
    assert exc_info.value.translation_key == "api_error"


async def test_add_parcel_tracking_fails(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A parcel that was added is no error, even if tracking it fails."""
    await _setup(hass, aioclient_mock, [])
    aioclient_mock.post(f"{API_URL}/user/{USER_ID}/add/parcel", json={})
    aioclient_mock.get(re.compile(rf"/user/{USER_ID}/parcel/"), status=500)
    result = await hass.services.async_call(
        DOMAIN,
        "add_parcel",
        {"tracking_id": "123", "carrier": "DHL"},
        blocking=True,
        return_response=True,
    )
    assert result["parcel_id"].startswith(f"{USER_ID}_p")


async def test_service_with_rejected_token(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A token rejected during a service call asks for a new login."""
    await _setup(hass, aioclient_mock, [])
    aioclient_mock.post(f"{API_URL}/user/{USER_ID}/add/parcel", status=401)
    with pytest.raises(HomeAssistantError) as exc_info:
        await hass.services.async_call(
            DOMAIN,
            "add_parcel",
            {"tracking_id": "123", "carrier": "DHL"},
            blocking=True,
        )
    assert exc_info.value.translation_key == "invalid_auth"
    await hass.async_block_till_done()
    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["step_id"] == "reauth_confirm"


async def test_remove_parcel_partly_fails(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Parcels deleted before an error lose their sensor right away."""
    parcels = [
        _parcel(trackingid="123"),
        _parcel("u1_p2", name="Buch", trackingid="123"),
    ]
    await _setup(hass, aioclient_mock, parcels)
    aioclient_mock.clear_requests()
    aioclient_mock.get(PARCELS_URL, json=parcels[1:])
    aioclient_mock.delete(f"{API_URL}/user/{USER_ID}/parcel/u1_p1/delete", json={})
    aioclient_mock.delete(f"{API_URL}/user/{USER_ID}/parcel/u1_p2/delete", status=500)
    with pytest.raises(HomeAssistantError) as exc_info:
        await hass.services.async_call(
            DOMAIN, "remove_parcel", {"tracking_id": "123"}, blocking=True
        )
    assert exc_info.value.translation_key == "api_error"
    await hass.async_block_till_done()
    assert hass.states.get("sensor.parcello_schuhe") is None
    assert hass.states.get("sensor.parcello_buch")


async def test_remove_parcel(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The service deletes the parcels with the tracking number."""
    await _setup(hass, aioclient_mock)
    aioclient_mock.delete(f"{API_URL}/user/{USER_ID}/parcel/u1_p1/delete", json={})
    await hass.services.async_call(
        DOMAIN, "remove_parcel", {"tracking_id": "tnu1_p1"}, blocking=True
    )
    assert any(call[0] == "DELETE" for call in aioclient_mock.mock_calls)

    with pytest.raises(ServiceValidationError) as exc_info:
        await hass.services.async_call(
            DOMAIN, "remove_parcel", {"tracking_id": "unknown"}, blocking=True
        )
    assert exc_info.value.translation_key == "parcel_not_found"


@pytest.mark.parametrize(
    ("fields", "seconds"),
    [
        ({}, 0),
        ({"prophesy_timestamp": _ts(4)}, _ts(4)),
        ({"prophesy_timestamp": _ts(4) * 1000}, _ts(4)),
    ],
)
async def test_mark_delivered(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, fields: dict, seconds: int
) -> None:
    """Parcels not delivered yet are marked as delivered."""
    await _setup(
        hass,
        aioclient_mock,
        [
            _parcel(trackingid="123", **fields),
            _parcel("u1_p2", trackingid="123", currentState=0),
        ],
    )
    url = f"{API_URL}/user/{USER_ID}/edit/parcel/u1_p1/asDelivered/{seconds}"
    aioclient_mock.post(url, json={})
    await hass.services.async_call(
        DOMAIN, "mark_delivered", {"tracking_id": "123"}, blocking=True
    )
    posts = [call for call in aioclient_mock.mock_calls if call[0] == "POST"]
    assert [str(call[1].with_query(None)) for call in posts] == [url]


async def test_update_parcel(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The whole parcel is sent back with the new name and address."""
    await _setup(hass, aioclient_mock, [_parcel(currentState=6)])
    current = _parcel(currentState=6, assigned_address=None, icon="shoe")
    aioclient_mock.get(f"{API_URL}/user/{USER_ID}/parcel/u1_p1", json=current)
    aioclient_mock.post(f"{API_URL}/user/{USER_ID}/edit/parcel/u1_p1", json={})
    await hass.services.async_call(
        DOMAIN,
        "update_parcel",
        {"tracking_id": "TNu1_p1", "name": "Stiefel", "use_default_address": True},
        blocking=True,
    )
    (post,) = (call for call in aioclient_mock.mock_calls if call[0] == "POST")
    assert post[2] == {
        "token": TOKEN,
        "id": USER_ID,
        "editParcel": {
            **current,
            "path": json.loads(current["path"]),
            "name": "Stiefel",
            "assigned_address": ADDRESSES[1],
        },
    }


@pytest.mark.parametrize(
    ("data", "key"),
    [
        ({}, "nothing_to_update"),
        ({"use_default_address": True}, "no_default_address"),
    ],
)
async def test_update_parcel_rejected(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, data: dict, key: str
) -> None:
    """Without a change nothing is sent."""
    await _setup(hass, aioclient_mock)
    aioclient_mock.clear_requests()
    aioclient_mock.get(PARCELS_URL, json=[_parcel()])
    aioclient_mock.get(ADDRESSES_URL, json=[])
    with pytest.raises(ServiceValidationError) as exc_info:
        await hass.services.async_call(
            DOMAIN, "update_parcel", {"tracking_id": "TNu1_p1", **data}, blocking=True
        )
    assert exc_info.value.translation_key == key
    assert all(call[0] == "GET" for call in aioclient_mock.mock_calls)


async def test_update_parcel_other_answer(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Another parcel in the answer is never written back."""
    await _setup(hass, aioclient_mock)
    aioclient_mock.get(f"{API_URL}/user/{USER_ID}/parcel/u1_p1", json=_parcel("u1_p9"))
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "update_parcel",
            {"tracking_id": "TNu1_p1", "name": "Stiefel"},
            blocking=True,
        )
    assert all(call[0] == "GET" for call in aioclient_mock.mock_calls)


async def test_service_without_entry(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """An unknown entry ID is rejected."""
    await _setup(hass, aioclient_mock)
    with pytest.raises(ServiceValidationError) as exc_info:
        await hass.services.async_call(
            DOMAIN,
            "add_parcel",
            {"tracking_id": "123", "config_entry_id": "unknown"},
            blocking=True,
        )
    assert exc_info.value.translation_key == "entry_not_found"


async def test_diagnostics(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The diagnostics contain no token, email or tracking data."""
    entry = await _setup(hass, aioclient_mock)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(diagnostics)
    for secret in (TOKEN, EMAIL, USER_ID, "TNu1_p1", "Köln", "Schuhe", "Paketzentrum"):
        assert secret not in text
    assert diagnostics["parcels"][0]["status"] == "in_transit"
    assert diagnostics["parcels"][0]["raw"]["carrier"] == "DHL"


async def test_diagnostics_hide_unknown_fields(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Of fields the integration does not know only the type is shown."""
    entry = await _setup(
        hass,
        aioclient_mock,
        [
            _parcel(
                receiver="Max Muster",
                zip=50667,
                verlauf=json.dumps([{"text": "Bei Nachbar Meier", "code": "C1"}]),
                is_express=False,
                note="",
            )
        ],
    )
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    raw = diagnostics["parcels"][0]["raw"]
    assert raw["receiver"] == "<str>"
    assert raw["zip"] == "<int>"
    assert raw["verlauf"] == [{"text": "<str>", "code": "C1"}]
    assert raw["is_express"] is False
    assert raw["note"] == ""
    assert raw["currentState"] == 1
    assert raw["prophesy_range"] == {"start": _ts(4), "end": _ts(6)}
    assert raw["path"][0]["code"] == "CODE_IN_TRANSIT"


async def test_logs_contain_no_personal_data(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Neither failed updates nor invalid parcels log personal data."""
    caplog.set_level("DEBUG", logger="custom_components.parcello")
    await _setup(hass, aioclient_mock, [_parcel(), {"name": "Max Muster"}])
    await _update(hass, aioclient_mock, freezer, status=500)
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.parcello")
    ]
    assert any("Skipping an invalid parcel" in message for message in messages)
    assert any("Error fetching parcello" in message for message in messages)
    for message in messages:
        for secret in (EMAIL, TOKEN, "Max Muster"):
            assert secret not in message


async def test_unload(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """The entry unloads."""
    entry = await _setup(hass, aioclient_mock)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED
