"""Converting a device tuya-local never discovered.

Conversion used to continue Home Assistant's discovery flow and nothing else,
so two kinds of device could not be converted at all:

  * heard by the bridge's own scan, but with no discovery flow in Home
    Assistant (flow consumed by an earlier attempt, or tuya-local restarted
    since) -- a dead checkbox and "power-cycle it and hope";
  * never heard at all, because broadcasts do not cross subnets or VLANs --
    listed as "not discovered" with nothing to do about it.

tuya-local's own "Add integration" flow reaches the same device form through
its "manual" setup mode, so neither needs discovery: an address and a key do.
"""
from __future__ import annotations

import pytest

flask = pytest.importorskip("flask")

from tuya_local_bridge import web  # noqa: E402
from tuya_local_bridge.convert import (  # noqa: E402
    ConversionResult,
    FlowError,
    abandon_flow,
    start_manual_flow,
)
from tuya_local_bridge.match import reconcile  # noqa: E402
from tuya_local_bridge.models import CloudDevice, LanDevice  # noqa: E402


class _Session:
    def devices(self):
        return [
            CloudDevice(id="near", name="porch", local_key="k1", online=True),
            CloudDevice(id="far", name="garage plug", local_key="k2", online=True),
        ]


class FakeHA:
    """Just enough of the flow API: starting, aborting, and what was opened."""

    def __init__(self, start_reply=None):
        self.started = []
        self.aborted = []
        self.start_reply = start_reply

    def start_flow(self, handler):
        self.started.append(handler)
        return self.start_reply or {"flow_id": f"manual{len(self.started)}", "step_id": "user"}

    def abort_flow(self, flow_id):
        self.aborted.append(flow_id)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    state = {"converted": [], "outcome": "created"}
    ha = FakeHA()

    monkeypatch.setattr(
        web.cloud_mod.TuyaCloudSession, "load", staticmethod(lambda p: _Session())
    )
    # "near" is on the LAN, but Home Assistant holds no discovery flow for it;
    # "far" is not heard anywhere.
    monkeypatch.setattr(web.ha_discovery, "from_home_assistant", lambda *a, **k: [])
    monkeypatch.setattr(
        web.ha_discovery, "converted_from_home_assistant", lambda *a, **k: set()
    )
    monkeypatch.setattr(
        web.discovery_mod,
        "scan",
        lambda seconds, *, force_subnet_scan=False: [
            LanDevice(id="near", ip="192.168.1.20", version="3.3")
        ],
    )
    monkeypatch.setattr(web, "reachable", lambda ip, **k: True)
    monkeypatch.setattr(web, "DirectFlowClient", lambda *a, **k: ha)

    def fake_convert(client, matched, flow_id, **kwargs):
        state["converted"].append((matched.id, matched.lan.ip, flow_id))
        if state["outcome"] == "needs_type":
            return ConversionResult(
                device_id=matched.id, status="needs_type", type_options=["plug||||"]
            )
        if state["outcome"] == "error":
            return ConversionResult(device_id=matched.id, status="error", message="connection")
        return ConversionResult(device_id=matched.id, status="created", entry_id="e1", title=matched.cloud.name)

    monkeypatch.setattr(web, "convert", fake_convert)

    app = web.create_app(
        state_dir=str(tmp_path),
        ha_url="http://ha.local:8123",
        ha_token="t",
        scan_seconds=1,
    )
    app.config.update(TESTING=True)
    return app.test_client(), state, ha


def test_a_device_with_no_discovery_flow_gets_a_setup_started_for_it(rig):
    client, state, ha = rig
    body = client.post("/convert", data={"device": "near"}).get_data(as_text=True)

    assert ha.started == ["tuya_local"]
    assert state["converted"] == [("near", "192.168.1.20", "manual1")]
    assert "no discovery flow" not in body


def test_an_undiscovered_device_converts_at_the_address_typed_for_it(rig):
    client, state, _ha = rig
    client.post("/convert", data={"device": "far", "addr__far": "10.0.20.7"})

    assert state["converted"] == [("far", "10.0.20.7", "manual1")]


def test_the_typed_address_survives_the_type_choice(rig):
    client, state, _ha = rig
    state["outcome"] = "needs_type"
    body = client.post(
        "/convert", data={"device": "far", "addr__far": "10.0.20.7"}
    ).get_data(as_text=True)

    assert 'name="addr__far" value="10.0.20.7"' in body
    assert 'name="flow__far" value="manual1"' in body

    state["outcome"] = "created"
    client.post(
        "/convert/finish",
        data={"type__far": "plug||||", "flow__far": "manual1", "addr__far": "10.0.20.7"},
    )
    assert state["converted"][-1] == ("far", "10.0.20.7", "manual1")


def test_the_confirm_page_knows_about_typed_addresses(rig):
    client, state, _ha = rig
    body = client.post(
        "/convert/confirm", data={"device": "far", "addr__far": "10.0.20.7"}
    ).get_data(as_text=True)

    assert "garage plug" in body
    assert "10.0.20.7" in body
    assert state["converted"] == [], "nothing is written before confirming"


def test_a_setup_the_bridge_opened_and_could_not_finish_is_closed(rig):
    client, state, ha = rig
    state["outcome"] = "error"
    client.post("/convert", data={"device": "near"})

    assert ha.aborted == ["manual1"], "a failed manual setup must not be left open"


@pytest.mark.parametrize("typed", ["", "not an ip", "8.8.8.8", "192.168.1.300"])
def test_only_a_private_address_is_taken(typed):
    result = reconcile([CloudDevice(id="far", name="plug", local_key="k")], [])
    web.with_typed_addresses(result, {"addr__far": typed})

    assert result.matched == []
    assert [c.id for c in result.cloud_only] == ["far"]


def test_a_keyless_device_is_never_moved_across():
    result = reconcile(
        [CloudDevice(id="sub", name="zigbee", local_key="")], [], include_unconvertible=True
    )
    web.with_typed_addresses(result, {"addr__sub": "192.168.1.9"})
    assert result.matched == []


def test_start_manual_flow_reports_an_abort():
    with pytest.raises(FlowError, match="already_configured"):
        start_manual_flow(FakeHA({"type": "abort", "reason": "already_configured"}))


def test_a_client_that_cannot_start_flows_says_why():
    class BrokerOnly:
        def continue_flow(self, flow_id, user_input):
            return {}

    with pytest.raises(FlowError, match="direct Home Assistant connection"):
        start_manual_flow(BrokerOnly())


def test_abandoning_never_raises():
    class Grumpy:
        def abort_flow(self, flow_id):
            raise RuntimeError("boom")

    abandon_flow(Grumpy(), "f1")
    abandon_flow(object(), "f1")
