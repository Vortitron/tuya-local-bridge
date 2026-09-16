"""Guard the add-on's start-up command against the CLI it actually invokes.

`--dir` is a top-level argument, so `serve --dir /data` fails to parse. That is
invisible until the add-on starts and immediately exits, which is a slow way to
find out.
"""
import pathlib
import re
import shlex

import pytest

from tuya_local_bridge.cli import build_parser

RUN_SH = pathlib.Path(__file__).resolve().parent.parent / "addon" / "run.sh"
CONFIG_YAML = RUN_SH.parent / "config.yaml"

# Stands in for whatever a shell variable/command-substitution would expand to
# at runtime, so the CLI parser has something to chew on.
PLACEHOLDER_PORT = "18"


def addon_argv():
    text = RUN_SH.read_text()
    match = re.search(r"exec tuya-local-bridge(.*?)(?:\n\n|\Z)", text, re.S)
    assert match, "could not find the exec line in run.sh"
    # Join the line continuations and drop the shell variable expansions.
    command = match.group(1).replace("\\\n", " ")
    command = re.sub(r'"\$\{[A-Z_]+\}"', PLACEHOLDER_PORT, command)
    return shlex.split(command)


@pytest.mark.skipif(not RUN_SH.exists(), reason="add-on not present")
def test_the_addon_start_command_parses():
    args = build_parser().parse_args(addon_argv())

    assert args.command == "serve"
    assert args.dir == "/data"
    assert args.port == int(PLACEHOLDER_PORT)
    assert args.host == "0.0.0.0"


@pytest.mark.skipif(not RUN_SH.exists(), reason="add-on not present")
def test_the_addon_uses_a_dynamic_ingress_port():
    """The add-on also sets host_network, which binds straight to a host port.

    A fixed port there can collide with anything else already using host
    networking -- 8099 did, with Zigbee2MQTT's default. ingress_port: 0 is
    Supervisor's documented fix for host-network add-ons: it picks a free
    port itself and hands it back via the Supervisor API, so run.sh must read
    it from there (bashio::addon.ingress_port) rather than hardcoding one.
    """
    config = CONFIG_YAML.read_text()
    declared = re.search(r"ingress_port:\s*(\d+)", config)
    assert declared and declared.group(1) == "0", (
        "ingress_port must be 0 so Supervisor assigns a free host port"
    )

    run_sh = RUN_SH.read_text()
    assert "bashio::addon.ingress_port" in run_sh
    assert "8099" not in run_sh
