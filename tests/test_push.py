"""Tests for pushing parsed Protocol v2 data to entities."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistant

from custom_components.ovms_hass import _async_connect_protocol
from custom_components.ovms_hass.api import LocationData, VehicleStatus
from custom_components.ovms_hass.coordinator import (
    OVMSDataCoordinator,
    OVMSProtocolClient,
)
from custom_components.ovms_hass.entities import SpeedSensor, VehicleTracker

from .test_poll import _api


def d_payload(doors5: str) -> str:
    """A D message payload with doors5 at index 17."""
    return ",".join([""] * 17 + [doors5])


LOCATION_PACKET = "39.25,-105.5,270,1820,1,1,42.5,78,0,8.25,1.4,0.3,8.1,93.5"


async def _wired(hass: HomeAssistant) -> tuple[OVMSDataCoordinator, OVMSProtocolClient]:
    coordinator = OVMSDataCoordinator(hass, _api(), "APA123")
    client = OVMSProtocolClient("h", "u", "p", "APA123")
    client.connect = MagicMock(side_effect=Exception("offline in tests"))
    client.start_reconnect = MagicMock()
    await _async_connect_protocol(coordinator, client)
    return coordinator, client


async def test_d_message_updates_hvac_entity_immediately(hass: HomeAssistant) -> None:
    """A D message with the HVAC bit set reaches listeners at once."""
    coordinator, client = await _wired(hass)
    listener = MagicMock()
    coordinator.async_add_listener(listener)

    client._parse_environment_message(d_payload("128"))

    assert coordinator.data["status"]["hvac"] is True
    listener.assert_called_once()


async def test_unchanged_protocol_data_does_not_notify(hass: HomeAssistant) -> None:
    """Repeating the same D message does not notify again."""
    coordinator, client = await _wired(hass)
    listener = MagicMock()
    coordinator.async_add_listener(listener)

    client._parse_environment_message(d_payload("128"))
    client._parse_environment_message(d_payload("128"))

    listener.assert_called_once()


async def test_push_does_not_reschedule_poll(hass: HomeAssistant) -> None:
    """Pushed data must not move the next REST poll."""
    coordinator, client = await _wired(hass)
    coordinator.async_add_listener(MagicMock())
    scheduled = coordinator._unsub_refresh
    assert scheduled is not None

    client._parse_environment_message(d_payload("128"))

    assert coordinator._unsub_refresh is scheduled


async def test_hvac_off_is_pushed(hass: HomeAssistant) -> None:
    """HVAC turning off is pushed too."""
    coordinator, client = await _wired(hass)
    listener = MagicMock()
    coordinator.async_add_listener(listener)

    client._parse_environment_message(d_payload("128"))
    client._parse_environment_message(d_payload("0"))

    assert coordinator.data["status"]["hvac"] is False
    assert listener.call_count == 2


async def test_callback_error_does_not_propagate(hass: HomeAssistant) -> None:
    """A failing callback must not break the reader loop."""
    client = OVMSProtocolClient("h", "u", "p", "APA123")
    client.on_protocol_data = MagicMock(side_effect=RuntimeError("boom"))

    client.update_protocol_data({"hvac": True})

    assert client.protocol_data["hvac"] is True


async def test_reader_pushes_location_without_rescheduling_poll(
    hass: HomeAssistant,
) -> None:
    coordinator, client = await _wired(hass)
    listener = MagicMock()
    coordinator.async_add_listener(listener)
    scheduled = coordinator._unsub_refresh
    frame = f"MP-0 L{LOCATION_PACKET}\r\n".encode()
    client.connected = client.authenticated = True
    client._rx_cipher = MagicMock()
    client._decrypt_message = lambda message: message
    client._reader = MagicMock()
    client._reader.readline = AsyncMock(side_effect=[frame, frame, b""])

    await client._background_reader_loop()

    tracker = VehicleTracker(coordinator, "APA123")
    assert (tracker.latitude, tracker.longitude, tracker.location_accuracy) == (
        39.25,
        -105.5,
        10,
    )
    location = coordinator.data["location"]
    assert location["direction"] == 270
    assert location["tripmeter"] == 78
    assert location["power"] == 8.25
    assert location["energyused"] == 1.4
    assert location["energyrecd"] == 0.3
    listener.assert_called_once()
    assert scheduled is not None
    assert coordinator._unsub_refresh is scheduled


@pytest.mark.parametrize(
    ("units", "expected"), [("K", 42.5), ("M", 68.39712), (None, 17)]
)
async def test_speed_uses_driving_packet_and_stops_on_ignition_off(
    hass: HomeAssistant, units: str | None, expected: float
) -> None:
    coordinator, client = await _wired(hass)
    coordinator.data["status"].update(units=units, speed=17)
    speed = SpeedSensor(coordinator, "APA123")

    client._parse_environment_message("128")
    assert speed.native_value == 17

    client._parse_location_message(LOCATION_PACKET)
    assert speed.native_value == pytest.approx(expected)
    client._parse_environment_message("0")
    assert speed.native_value == 0


async def test_partial_location_keeps_previous_valid_coordinates(
    hass: HomeAssistant,
) -> None:
    coordinator, client = await _wired(hass)
    client._parse_location_message(LOCATION_PACKET)
    client._parse_location_message("90.01,nan,inf,,0,0,nan,,,bad,,,")
    client._parse_location_message("bad")

    location = coordinator.data["location"]
    assert (location["latitude"], location["longitude"]) == (39.25, -105.5)
    assert location["direction"] == 270
    assert location["gpslock"] is False
    assert location["stalegps"] is True
    assert location["speed"] == 42.5
    assert location["power"] == 8.25
    rest_location = LocationData.from_dict({"gpslock": "1", "stalegps": "1"})
    assert rest_location.gpslock is True
    assert rest_location.stalegps is False


async def test_rest_poll_keeps_packets_received_during_fetch(
    hass: HomeAssistant,
) -> None:
    coordinator, client = await _wired(hass)
    client._parse_environment_message("128")
    client._parse_location_message(LOCATION_PACKET)
    started = asyncio.Event()
    release = asyncio.Event()

    async def fetch_location(_vehicle_id: str) -> LocationData:
        started.set()
        await release.wait()
        return LocationData(latitude=40, longitude=-103, m_msgtime_l="2026-12-22 17:00:00")

    coordinator.api_client.get_location.side_effect = fetch_location
    coordinator.api_client.get_status.return_value = VehicleStatus(caron=True, soc=76)
    poll = asyncio.create_task(coordinator._async_update_data())
    await started.wait()
    client._parse_location_message(LOCATION_PACKET)
    client._parse_environment_message("0")
    release.set()
    data = await poll

    assert data["location"]["latitude"] == 39.25
    assert data["location"]["longitude"] == -105.5
    assert data["location"]["m_msgtime_l"] == "2026-12-22 17:00:00"
    assert data["status"]["caron"] is False
    assert data["status"]["soc"] == 76

    data = await coordinator._async_update_data()
    assert data["location"]["latitude"] == 40
    assert data["status"]["caron"] is True
