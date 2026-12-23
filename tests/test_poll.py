"""Tests for the REST poll in the coordinator."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, call

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.ovms_hass.api import (
    ChargeStatus,
    LocationData,
    OVMSApiClient,
    OVMSConnectionError,
    TPMSData,
    VehicleInfo,
    VehicleStatus,
)
from custom_components.ovms_hass.coordinator import OVMSCommandError, OVMSDataCoordinator
from custom_components.ovms_hass.entities import CabinTemperatureSensor

DOWN = OVMSConnectionError("down")


def _api(soc: int = 80, connected: int = 1) -> MagicMock:
    api = MagicMock(spec=OVMSApiClient)
    api.get_status = AsyncMock(return_value=VehicleStatus(soc=soc))
    api.get_charge = AsyncMock(return_value=ChargeStatus(chargelimit=90))
    api.get_location = AsyncMock(return_value=LocationData(latitude=59.0))
    api.get_tpms = AsyncMock(return_value=TPMSData(fl_pressure=250.0))
    api.list_vehicles = AsyncMock(return_value=[VehicleInfo("APA123", connected, 0, 0)])
    return api


async def test_failed_section_keeps_previous_values(hass: HomeAssistant) -> None:
    """One failed fetch must not blank that section's sensors."""
    api = _api(soc=80)
    coord = OVMSDataCoordinator(hass, api, "APA123")
    await coord._async_update_data()

    api.get_status.side_effect = DOWN
    api.get_charge.return_value = ChargeStatus(chargelimit=70)
    data = await coord._async_update_data()

    assert data["status"]["soc"] == 80
    assert data["charge"]["chargelimit"] == 70


async def test_failed_connection_fetch_keeps_previous_state(
    hass: HomeAssistant,
) -> None:
    """A failed fetch must not make the car look disconnected."""
    api = _api(connected=1)
    coord = OVMSDataCoordinator(hass, api, "APA123")
    await coord._async_update_data()

    api.list_vehicles.side_effect = DOWN
    data = await coord._async_update_data()

    assert data["vehicle"]["v_net_connected"] == 1


async def test_connection_poll_uses_vehicle_list_without_attaching_an_app(
    hass: HomeAssistant,
) -> None:
    api = _api()
    api.list_vehicles.return_value = [
        VehicleInfo("OTHER", 0, 0, 0),
        VehicleInfo("APA123", 1, 2, 3),
    ]
    coord = OVMSDataCoordinator(hass, api, "apa123")

    data = await coord._async_update_data()

    assert data["vehicle"] == {
        "v_net_connected": 1,
        "v_apps_connected": 2,
        "v_btcs_connected": 3,
    }
    api.list_vehicles.assert_awaited_once()
    api.get_vehicle.assert_not_called()


async def test_all_fetches_failing_raises_update_failed(hass: HomeAssistant) -> None:
    """With nothing fetched, entities should go unavailable, not keep old data."""
    api = _api()
    for method in ("get_status", "get_charge", "get_location", "get_tpms", "list_vehicles"):
        getattr(api, method).side_effect = DOWN
    coord = OVMSDataCoordinator(hass, api, "APA123")

    with pytest.raises(UpdateFailed):
        await coord._async_update_data()


async def test_pushed_values_survive_failed_status_fetch(hass: HomeAssistant) -> None:
    """Protocol v2 values stay in the status when its REST fetch fails."""
    api = _api()
    coord = OVMSDataCoordinator(hass, api, "APA123")
    coord.ovms_client = MagicMock(protocol_data={"hvac": True})
    await coord._async_update_data()

    api.get_status.side_effect = DOWN
    data = await coord._async_update_data()

    assert data["status"]["hvac"] is True


async def test_leaf_charge_policy_from_vehicle_reply(hass: HomeAssistant) -> None:
    """Read both metrics from one reply and clear them when telemetry is absent."""
    api = _api()
    api.get_status.return_value = VehicleStatus(car_type="NL")
    api.list_vehicles.return_value = [VehicleInfo("LEAF", 1, 1, 0)]
    coord = OVMSDataCoordinator(hass, api, "LEAF")
    coord.ovms_client = MagicMock(connected=True, protocol_data={})
    coord.async_send_command = AsyncMock(
        return_value={
            "message": (
                "xnl.v.c.policy.hold       manual_stop\r"
                "xnl.v.c.policy.override   double_plug\r"
            ),
        }
    )

    data = await coord._async_update_data()
    assert data["leaf_charge_policy"] == {"hold": "Manually stopped", "override": "Double plug"}
    assert coord.async_send_command.await_args_list == [
        call("7,metrics list xnl.v.c.policy.", "Leaf charge policy query", refresh=False),
        call("7,metrics list -s v.e.cabintemp", "Leaf cabin temperature query", refresh=False),
    ]

    coord.async_send_command.return_value = {"message": "Unrecognised metric name\r"}
    assert (await coord._async_update_data())["leaf_charge_policy"] == {}

    coord.async_send_command.reset_mock()
    api.list_vehicles.return_value = [VehicleInfo("LEAF", 0, 1, 0)]
    assert (await coord._async_update_data())["leaf_charge_policy"] == {}
    coord.async_send_command.assert_not_awaited()


@pytest.mark.parametrize("unavailable_reply", ["[99S] v.e.cabintemp 17.2222°C", "[---] v.e.cabintemp"])
async def test_leaf_cabin_temperature_availability(
    hass: HomeAssistant, unavailable_reply: str
) -> None:
    """The module flag hides the cached value until a fresh sample is reported."""
    api = _api()
    api.get_status.return_value = VehicleStatus(car_type="NL", temperature_cabin=17.2222)
    coord = OVMSDataCoordinator(hass, api, "APA123")
    coord.ovms_client = MagicMock(connected=True, protocol_data={})
    cabin_reply = "[05-] v.e.cabintemp 17.2222°C"

    async def send_command(command, _label, *, refresh):
        assert refresh is False
        if command == "7,metrics list -s v.e.cabintemp":
            if cabin_reply is None:
                raise OVMSCommandError("Module query timed out")
            return {"message": cabin_reply}
        return {"message": ""}

    coord.async_send_command = AsyncMock(side_effect=send_command)
    cabin = CabinTemperatureSensor(coord, "APA123")
    await coord._async_update_data()
    assert cabin.available

    cabin_reply = unavailable_reply
    await coord._async_update_data()
    assert not cabin.available

    cabin_reply = None
    await coord._async_update_data()
    assert not cabin.available

    cabin_reply = "[05-] v.e.cabintemp 17.2222°C"
    await coord._async_update_data()
    assert cabin.available
    assert cabin.native_value == 17.2222
