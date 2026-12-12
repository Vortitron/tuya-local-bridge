"""After a power cut, moved devices must be found without anyone pressing a button.

GamlaBio, 12 Dec 2026: switching the house's power feed dropped a dozen Tuya
devices at 15:59. They came back on new DHCP addresses, and tuya-local kept
dialling the old ones. The bridge's scheduled heal ran at 16:56 and repaired
nothing, for two reasons, both tested here:

* it compared tuya-local's entries against the *cached* scan, taken at 11:03
  when the owner last opened the page. That scan had every device exactly
  where the entries said, so nothing looked moved;
* the next pass was six hours away, and nothing else was watching.
"""
from __future__ import annotations

import pytest

flask = pytest.importorskip("flask")

from tuya_local_bridge import heal, web  # noqa: E402
from tuya_local_bridge.heal import OutageTrigger, tuya_ids_for  # noqa: E402
from tuya_local_bridge.models import CloudDevice, LanDevice  # noqa: E402

BULB = "bf1ca00f2963c8dab2mvya"
LAMP = "bf9986ce08f32502cbglz1"  # converted too, and fine throughout
BEFORE, AFTER = "192.168.1.172", "192.168.1.171"
LAMP_IP = "192.168.1.50"
REGISTRY = [
    {
        "id": "ha-gold-1",
        "config_entries": ["entry-gold-1"],
        "identifiers": [["tuya_local", BULB]],
    },
    {
        "id": "ha-lamp",
        "config_entries": ["entry-lamp"],
        "identifiers": [["tuya_local", LAMP]],
    },
]


class _Session:
    def devices(self):
        return [CloudDevice(id=BULB, name="gold light 1", local_key="k", online=True)]


class _OptionsFlows:
    """tuya-local's options form, pre-filled with what the entry holds."""

    def __init__(self, network):
        self.network = network
        self.submitted: list[dict] = []
        self.aborted: list[str] = []
        self.opened: list[str] = []

    def start_options_flow(self, entry_id):
        self.opened.append(entry_id)
        return {
            "type": "form",
            "flow_id": f"flow-{len(self.aborted) + len(self.submitted)}",
            "step_id": "user",
            "data_schema": [
                {"name": "local_key", "default": "k"},
                {
                    "name": "host",
                    "default": LAMP_IP
                    if entry_id == "entry-lamp"
                    else self.network["configured"],
                },
                {"name": "protocol_version", "default": "3.3"},
                {"name": "poll_only", "default": False},
            ],
        }

    def abort_options_flow(self, flow_id):
        self.aborted.append(flow_id)

    def continue_options_flow(self, flow_id, user_input):
        self.submitted.append(user_input)
        self.network["configured"] = user_input["host"]
        return {"type": "create_entry"}

    def reload_entry(self, entry_id):
        pass


@pytest.fixture
def house(tmp_path, monkeypatch):
    network = {
        "broadcasting": BEFORE,
        "configured": BEFORE,
        "dark": set(),
        "scans": 0,
        "registry_reads": 0,
    }
    flows = _OptionsFlows(network)

    (tmp_path / "session.json").write_text("{}")
    monkeypatch.setattr(
        web.cloud_mod.TuyaCloudSession, "load", staticmethod(lambda p: _Session())
    )
    # A converted device's discovery flow is gone; only a scan sees it.
    monkeypatch.setattr(web.ha_discovery, "from_home_assistant", lambda *a, **k: [])
    monkeypatch.setattr(
        web.ha_discovery, "converted_from_home_assistant", lambda *a, **k: {BULB}
    )
    def registry(*a, **k):
        network["registry_reads"] += 1
        return REGISTRY

    monkeypatch.setattr(web.ha_discovery, "device_registry_direct", registry)
    monkeypatch.setattr(heal, "DirectOptionsFlowClient", lambda *a, **k: flows)
    monkeypatch.setattr(
        heal, "dark_device_ids", lambda *a, **k: set(network["dark"])
    )

    def scan(seconds, *, force_subnet_scan=False):
        network["scans"] += 1
        heard = [LanDevice(id=LAMP, ip=LAMP_IP, version="3.3")]
        if network["broadcasting"]:
            heard.append(LanDevice(id=BULB, ip=network["broadcasting"], version="3.3"))
        return heard

    monkeypatch.setattr(web.discovery_mod, "scan", scan)

    app = web.create_app(
        state_dir=str(tmp_path),
        ha_url="http://ha.local:8123",
        ha_token="t",
        scan_seconds=1,
        # No background threads: the tests drive each pass themselves.
        heal_interval_hours=0,
    )
    return app.extensions["tuya_local_bridge"], network, flows


def test_heal_does_not_trust_a_scan_from_before_the_move(house):
    """The 16:56 pass: a recent-looking cached scan still has the old address."""
    bridge, network, flows = house
    bridge["lan_scan_fresh"]()  # the owner opens the page in the morning
    network["broadcasting"] = AFTER  # the power drops, DHCP moves the bulb

    repaired = bridge["heal_once"]()

    assert repaired == 1, "heal compared against the old scan and saw no move"
    assert network["configured"] == AFTER
    assert flows.submitted[-1]["host"] == AFTER


def test_heal_waits_for_its_own_scan(house):
    bridge, network, _flows = house
    bridge["lan_scan_fresh"]()
    before = network["scans"]

    bridge["heal_once"]()

    assert network["scans"] == before + 1


def test_a_failed_scan_skips_the_pass_rather_than_using_an_old_one(house, monkeypatch):
    bridge, network, flows = house
    bridge["lan_scan_fresh"]()
    network["broadcasting"] = AFTER

    def broken(seconds, *, force_subnet_scan=False):
        raise OSError("network unreachable")

    monkeypatch.setattr(web.discovery_mod, "scan", broken)

    assert bridge["heal_once"]() == 0
    assert flows.submitted == []


def test_devices_going_dark_start_a_heal_without_waiting_for_the_schedule(house):
    bridge, network, _flows = house
    trigger = OutageTrigger(first_delay=60, max_delay=3600)
    network["broadcasting"] = AFTER
    network["dark"] = {"ha-gold-1"}

    assert not bridge["watch_once"](trigger, now=1000), "give it a minute to come back"
    assert network["configured"] == BEFORE
    assert bridge["watch_once"](trigger, now=1061)
    assert network["configured"] == AFTER


def test_nothing_dark_means_no_pass(house):
    bridge, network, _flows = house
    trigger = OutageTrigger(first_delay=0)

    assert not bridge["watch_once"](trigger, now=1000)
    assert network["scans"] == 0, "a quiet house costs one template render, not a scan"


class TestOutageTrigger:
    def test_waits_before_the_first_look(self):
        t = OutageTrigger(first_delay=60)
        assert not t.observe({"a"}, 0)
        assert not t.observe({"a"}, 59)
        assert t.observe({"a"}, 60)

    def test_a_device_that_stays_dark_is_looked_for_less_and_less(self):
        t = OutageTrigger(first_delay=60, max_delay=300)
        t.observe({"a"}, 0)
        assert t.observe({"a"}, 60)
        t.healed(60)
        assert not t.observe({"a"}, 179)
        assert t.observe({"a"}, 180)
        t.healed(180)  # 240 s now
        t.healed(420)  # capped at 300 s
        assert not t.observe({"a"}, 719)
        assert t.observe({"a"}, 720)

    def test_a_newly_dark_device_gets_the_short_wait_again(self):
        """A bulb switched off for the week must not slow the next outage down."""
        t = OutageTrigger(first_delay=60, max_delay=3600)
        t.observe({"off"}, 0)
        for now in (60, 180, 420, 900):
            t.observe({"off"}, now)
            t.healed(now)
        assert not t.observe({"off", "moved"}, 1000)
        assert t.observe({"off", "moved"}, 1060)

    def test_everything_back_resets(self):
        t = OutageTrigger(first_delay=60)
        t.observe({"a"}, 0)
        t.observe(set(), 10)
        assert t.due is None
        assert not t.observe({"a"}, 20)
        assert t.observe({"a"}, 80)


def test_tuya_ids_come_from_the_registry():
    registry = [
        *REGISTRY,
        {"id": "ha-cloud", "config_entries": ["c"], "identifiers": [["tuya", "x"]]},
    ]
    assert tuya_ids_for(registry, {"ha-gold-1", "ha-cloud", "gone"}) == {BULB}


def test_dark_devices_reads_one_template(monkeypatch):
    calls = []

    class _Response:
        text = '["ha-gold-1", "ha-bulb-2"]'

        def raise_for_status(self):
            pass

    def post(url, **kwargs):
        calls.append((url, kwargs["json"]["template"]))
        return _Response()

    monkeypatch.setattr(heal.requests, "post", post)

    assert heal.dark_device_ids("http://supervisor/core", "t") == {"ha-gold-1", "ha-bulb-2"}
    assert calls[0][0] == "http://supervisor/core/api/template"
    assert "integration_entities('tuya_local')" in calls[0][1]


def test_an_unplugged_device_costs_a_listen_and_nothing_else(house):
    """Retrying for a lamp that is simply off must not churn Home Assistant."""
    bridge, network, flows = house
    trigger = OutageTrigger(first_delay=0)
    network["broadcasting"] = None  # unplugged: nothing to hear
    network["dark"] = {"ha-gold-1"}

    bridge["watch_once"](trigger, now=1000)
    reads_after_noticing = network["registry_reads"]
    bridge["watch_once"](trigger, now=5000)

    assert network["scans"] == 2
    assert flows.opened == [], "no settings forms opened for a device nobody can hear"
    assert network["registry_reads"] == reads_after_noticing, (
        "the registry is read once when the device goes dark, not every look"
    )


def test_a_look_only_touches_the_dark_devices_it_hears(house):
    bridge, network, flows = house
    trigger = OutageTrigger(first_delay=0)
    network["broadcasting"] = AFTER
    network["dark"] = {"ha-gold-1"}

    bridge["watch_once"](trigger, now=1000)

    assert flows.opened == ["entry-gold-1", "entry-gold-1"], (
        "read the dark bulb's settings, then repair it; leave the working lamp alone"
    )
    assert network["configured"] == AFTER


def test_a_device_plugged_in_after_a_day_is_found_within_ten_minutes(house):
    """However long it was off: the back-off is capped, not open-ended."""
    bridge, network, _flows = house
    trigger = OutageTrigger()  # the defaults the add-on runs with
    network["broadcasting"] = None
    network["dark"] = {"ha-gold-1"}

    now = 0
    while now < 24 * 3600:  # a day unplugged, watched every minute
        bridge["watch_once"](trigger, now=now)
        now += 60
    network["broadcasting"] = AFTER  # plugged in, on a new address
    plugged_in = now
    while network["configured"] != AFTER and now < plugged_in + 3600:
        bridge["watch_once"](trigger, now=now)
        now += 60

    assert network["configured"] == AFTER
    assert now - plugged_in <= 11 * 60
