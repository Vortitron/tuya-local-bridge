"""A small web UI for reviewing and converting devices.

Deliberately server-rendered with no external assets: it is meant to run behind
Home Assistant ingress, where a strict CSP blocks CDN scripts and fonts, and to
work on a phone while you are stood next to the device you just power-cycled.

Conversion is two-phase because tuya-local asks which device type to use and
that choice is genuinely the user's — see :mod:`tuya_local_bridge.convert`.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any

from flask import Flask, redirect, render_template_string, request, url_for

from . import __version__, ha_discovery
from . import cloud as cloud_mod
from . import discovery as discovery_mod
from .convert import (
    TUYA_LOCAL_PORT,
    DirectFlowClient,
    VomeHomeFlowClient,
    abandon_flow,
    convert,
    reachable,
    start_manual_flow,
)
from .heal import DirectOptionsFlowClient
from .match import drop_shared_addresses, merge_lan, reconcile
from .models import LanDevice, MatchedDevice
from .store import SMART_LIFE, ProvenanceStore
from .swap import (
    DirectEntityRegistry,
    VomeHomeEntityRegistry,
    add_manual_pairs,
    apply_rename,
    apply_swap,
    candidates_for,
    device_display_name,
    entities_for_device,
    plan_rename,
    plan_swap,
    suggest_predecessors,
)

logger = logging.getLogger(__name__)


class ScanUnavailable(RuntimeError):
    """No scan result recent enough to act on."""


# How often to ask Home Assistant whether any converted device has gone dark,
# how long to give a device that just dropped before the first look, and the
# longest gap between looks while it stays dark. The cap is what decides how
# soon a lamp unplugged for a week is found once it is plugged in somewhere
# new; a look that hears none of the dark devices costs one passive listen
# and nothing else, so ten minutes is cheap.
OUTAGE_POLL_SECONDS = 60
OUTAGE_FIRST_DELAY = 60
OUTAGE_MAX_DELAY = 600

# How long a key can go unconfirmed before the page offers to refresh it.
# Long enough not to nag, short enough to notice before a re-pairing is
# forgotten about.
UNVERIFIED_KEY_SECONDS = 30 * 24 * 3600

# Re-reading every automation is expensive; they change rarely.
AUTOMATION_CACHE_SECONDS = 600

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{% if refresh_seconds %}<meta http-equiv="refresh" content="{{ refresh_seconds }}">{% endif %}
<title>Tuya Local Bridge</title>
<style>
  :root {
    --bg:#f6f7f9; --fg:#1c1e21; --muted:#6b7280; --card:#fff; --line:#e3e6ea;
    --accent:#0b7285; --ok:#0f7b3f; --warn:#9a6700; --err:#b42318;
  }
  @media (prefers-color-scheme: dark) {
    :root { --bg:#15181c; --fg:#e6e8eb; --muted:#9aa3ad; --card:#1d2126;
            --line:#2c3238; --accent:#3bb3c9; --ok:#4ec97f; --warn:#e0b341; --err:#f0796a; }
  }
  * { box-sizing:border-box; }
  body { margin:0; padding:1.25rem; background:var(--bg); color:var(--fg);
         font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif; }
  h1 { font-size:1.3rem; margin:0 0 .25rem; }
  h2 { font-size:1rem; margin:1.5rem 0 .5rem; }
  .sub { color:var(--muted); margin:0 0 1.25rem; }
  .counts { display:flex; flex-wrap:wrap; gap:.5rem; margin-bottom:1rem; }
  .pill { background:var(--card); border:1px solid var(--line); border-radius:999px;
          padding:.25rem .7rem; font-size:.85rem; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:10px;
          overflow:hidden; margin-bottom:1rem; }
  table { width:100%; border-collapse:collapse; }
  th,td { text-align:left; padding:.55rem .7rem; border-bottom:1px solid var(--line);
          font-size:.9rem; }
  th { color:var(--muted); font-weight:600; font-size:.78rem; text-transform:uppercase;
       letter-spacing:.03em; }
  tr:last-child td { border-bottom:none; }
  code { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:.85em; }
  .wrap { overflow-x:auto; }
  button { background:var(--accent); color:#fff; border:0; border-radius:8px;
           padding:.6rem 1.1rem; font-size:.95rem; cursor:pointer; }
  button:disabled { opacity:.5; cursor:default; }
  select { padding:.35rem; border-radius:6px; border:1px solid var(--line);
           background:var(--card); color:var(--fg); max-width:100%; }
  .muted { color:var(--muted); }
  .ok { color:var(--ok); } .warn { color:var(--warn); } .err { color:var(--err); }
  .note { background:var(--card); border:1px solid var(--line); border-left:3px solid var(--warn);
          border-radius:6px; padding:.7rem .9rem; margin-bottom:1rem; font-size:.9rem; }
  .qr { background:#fff; padding:1rem; border-radius:10px; display:inline-block; }
  form.inline { display:inline; }
  .version { color:var(--muted); font-size:.78rem; margin-top:2rem;
             border-top:1px solid var(--line); padding-top:.6rem; }
  .scanning { display:flex; align-items:center; gap:.7rem; }
  .working { display:none; align-items:center; gap:.7rem; margin-top:1rem; }
  .working.on { display:flex; }
  .spinner { width:1.1rem; height:1.1rem; border:2px solid var(--line);
             border-top-color:var(--fg); border-radius:50%;
             animation:spin 0.9s linear infinite; flex:none; }
  @keyframes spin { to { transform:rotate(360deg); } }
  @media (prefers-reduced-motion: reduce) { .spinner { animation-duration:3s; } }
</style></head><body>
<h1>Tuya Local Bridge</h1>
<p class="sub">{{ subtitle }}</p>
{{ body|safe }}
<p class="version">Tuya Local Bridge {{ version }}</p>
<script>
/* Converting talks to Home Assistant and, when a device has moved, scans the
 * whole subnet looking for it. That can run past a minute with nothing on
 * screen, which is indistinguishable from a page that has died -- so say what
 * is happening and keep counting, rather than leaving a still button and a
 * blank wait.
 *
 * Progressive enhancement only: without this the form still submits. */
(function () {
  var forms = document.querySelectorAll('form[data-working]');
  for (var i = 0; i < forms.length; i++) {
    wire(forms[i]);
  }

  function wire(form) {
    form.addEventListener('submit', function () {
      var button = form.querySelector('button');
      if (button) { button.disabled = true; }

      var box = document.createElement('div');
      box.className = 'working on';
      box.setAttribute('role', 'status');
      box.setAttribute('aria-live', 'polite');
      box.innerHTML = '<div class="spinner"></div>';

      var text = document.createElement('div');
      box.appendChild(text);
      form.appendChild(box);

      var note = form.getAttribute('data-working');
      var slow = form.hasAttribute('data-slow');
      var started = Date.now();

      function tick() {
        var seconds = Math.round((Date.now() - started) / 1000);
        text.textContent = note + ' ' + seconds + 's.' + (
          slow && seconds > 25
            ? ' Still going \u2014 a device that has moved is being looked for,'
              + ' which takes a minute or two. Leave this page open.'
            : ''
        );
      }

      tick();
      setInterval(tick, 1000);
    });
  }
})();
</script>
</body></html>"""


def create_app(
    state_dir: str,
    *,
    instance_id: str | None = None,
    vomehome_token: str | None = None,
    api_url: str = "https://vome.io",
    ha_url: str | None = None,
    ha_token: str | None = None,
    scan_seconds: int = 0,
    scan_cache_seconds: int = 300,
    heal_interval_hours: float = 0,
) -> Flask:
    """Build the app.

    Either give it VomeHome credentials (``instance_id`` + ``vomehome_token``)
    or direct Home Assistant ones (``ha_url`` + ``ha_token``).

    ``scan_seconds`` enables a UDP scan alongside Home Assistant's discovery.
    The two sources miss different devices, so merging them sees more than
    either alone — but a scan takes most of a minute, so the result is cached
    for ``scan_cache_seconds`` and refreshed on demand rather than per request.
    """
    app = Flask(__name__)
    app.config["STATE_DIR"] = state_dir

    # Home Assistant ingress serves the add-on under a generated prefix such
    # as /api/hassio_ingress/<token>/ and passes it in a header. An app that
    # ignores it emits absolute URLs like /login, which escape the prefix and
    # land on Home Assistant's own root — a 404, with nothing to suggest the
    # add-on is the thing at fault.
    #
    # Setting SCRIPT_NAME is the standard fix: url_for then generates prefixed
    # URLs everywhere, without every handler having to know it is behind a
    # proxy. The header is only present via ingress, so direct access is
    # unaffected.
    #
    # Which header: Supervisor 2026.12 added the standard X-Forwarded-Prefix
    # (same value) and deprecated X-Ingress-Path, which goes in HA 2027.12.
    # Read the new one first and fall back to the old one for older
    # Supervisors. Exactly one is applied: both carry the same prefix, so
    # applying both would prefix every URL twice.
    class _IngressPrefix:
        def __init__(self, wsgi_app):
            self.wsgi_app = wsgi_app

        def __call__(self, environ, start_response):
            prefix = (
                environ.get("HTTP_X_FORWARDED_PREFIX")
                or environ.get("HTTP_X_INGRESS_PATH", "")
            )
            if prefix:
                environ["SCRIPT_NAME"] = prefix.rstrip("/")
                path = environ.get("PATH_INFO", "")
                if path.startswith(prefix):
                    environ["PATH_INFO"] = path[len(prefix):] or "/"
            return self.wsgi_app(environ, start_response)

    app.wsgi_app = _IngressPrefix(app.wsgi_app)

    session_path = os.path.join(state_dir, "session.json")
    store_path = os.path.join(state_dir, "provenance.json")

    def use_broker() -> bool:
        """Whether to go via the VomeHome broker rather than straight to HA.

        A direct connection wins whenever one is configured — that is what a
        plain install and the add-on both have. The broker is for reaching an
        instance this process cannot route to itself.
        """
        return not (ha_url and ha_token) and bool(instance_id and vomehome_token)

    def flow_client():
        if use_broker():
            return VomeHomeFlowClient(instance_id, vomehome_token, api_url)
        if ha_url and ha_token:
            return DirectFlowClient(ha_url, ha_token)
        raise RuntimeError("no Home Assistant credentials configured")

    def cloud_inventory() -> list:
        """Every device we hold a key for.

        The Smart Life session plus anything fetched from a vendor account --
        LEDVANCE and the like are separate Tuya accounts this login cannot see.
        Every page that acts on a device has to agree with the page that listed
        it: when only the status page folded these in, selecting a LEDVANCE
        bulb and pressing convert produced "nothing selected", because the
        device was real on one page and absent on the next.
        """
        session = cloud_mod.TuyaCloudSession.load(session_path)
        devices = session.devices()
        store = ProvenanceStore(store_path)
        return devices + stored_devices(store, {d.id for d in devices})

    def entity_registry():
        if use_broker():
            return VomeHomeEntityRegistry(instance_id, vomehome_token, api_url)
        return DirectEntityRegistry(ha_url, ha_token)

    def device_map():
        """Tuya device id -> {domain: Home Assistant device id}.

        A converted device exists twice, once from the cloud integration and
        once from tuya-local. That pairing is what makes the swap possible.
        """
        if use_broker():
            raw = ha_discovery.device_registry_vomehome(
                instance_id, vomehome_token, api_url
            )
            owners = ha_discovery.config_entry_domains_vomehome(
                instance_id, vomehome_token, api_url
            )
        else:
            raw = ha_discovery.device_registry_direct(ha_url or "", ha_token or "")
            owners = ha_discovery.config_entry_domains_direct(ha_url or "", ha_token or "")
        return ha_discovery.map_devices(raw, entry_domains=owners)

    def rename_devices(registry, store, tuya_id: str) -> str | None:
        """Give the local device the predecessor's name."""
        mapping = (device_map().get(tuya_id)) or {}
        registry_devices = {d["id"]: d for d in raw_device_registry()}
        record = store.get(tuya_id)
        local_id = mapping.get("tuya_local") or (
            record.local_device_id if record else ""
        )
        cloud = registry_devices.get(predecessor_of(tuya_id, mapping, store))
        local = registry_devices.get(local_id or "")
        if not cloud or not local:
            return None
        return apply_rename(registry, store, tuya_id, cloud, local)

    def raw_device_registry():
        if use_broker():
            return ha_discovery.device_registry_vomehome(
                instance_id, vomehome_token, api_url
            )
        return ha_discovery.device_registry_direct(ha_url or "", ha_token or "")

    def devices_needing_a_rename(store) -> list[tuple[str, str]]:
        """Swapped devices whose names never followed. (tuya id, name)."""
        devices = device_map()
        registry_devices = {d["id"]: d for d in raw_device_registry()}
        pending = []
        for tuya_id, record in store.devices.items():
            if record.active_migration is None:
                continue
            mapping = devices.get(tuya_id) or {}
            cloud = registry_devices.get(predecessor_of(tuya_id, mapping, store))
            local = registry_devices.get(
                mapping.get("tuya_local") or record.local_device_id or ""
            )
            if not cloud or not local:
                continue
            if plan_rename(cloud, local) is not None:
                pending.append((tuya_id, record.name or tuya_id))
        return pending

    def automation_store():
        """Automation configs are REST-only, so this needs a direct connection."""
        if not (ha_url and ha_token):
            return None
        from .automations import AutomationStore

        return AutomationStore(ha_url, ha_token)

    automation_cache: dict[str, Any] = {"at": 0.0, "found": []}

    def automations_pointing_at_cloud(store, force: bool = False):
        """Cached: this reads every automation, and there can be hundreds.

        Ninety-eight configs on one real install, one HTTP call each, on every
        render of the status page — which is the difference between a page and
        a wait. It changes only when somebody edits an automation or converts
        a device, so a few minutes of staleness costs nothing.
        """
        fresh = (time.time() - automation_cache["at"]) < AUTOMATION_CACHE_SECONDS
        if fresh and not force:
            return automation_cache["found"]
        found = _scan_automations(store)
        automation_cache.update(at=time.time(), found=found)
        return found

    def _scan_automations(store):
        """[(tuya_id, device name, [(automation_id, alias, count)])].

        Only for devices whose ids have already moved: before that, pointing at
        the cloud device is not a mistake, it is where the device still is.
        """
        from .automations import automation_ids, count_references

        configs_api = automation_store()
        if configs_api is None:
            return []

        devices = device_map()
        registry = entity_registry()
        ids = automation_ids(registry.list_entities())

        wanted = []
        for tuya_id, record in store.devices.items():
            if record.active_migration is None:
                continue
            mapping = devices.get(tuya_id) or {}
            cloud_device = predecessor_of(tuya_id, mapping, store)
            local_device = mapping.get("tuya_local") or record.local_device_id
            if cloud_device and local_device:
                wanted.append((tuya_id, record.name or tuya_id, cloud_device, local_device))
        if not wanted:
            return []

        # One pass over the automations, checked against every device, rather
        # than re-reading ninety-odd configs per device.
        configs = {}
        for automation_id in ids:
            try:
                config = configs_api.get(automation_id)
            except Exception:
                logger.warning("could not read automation %s", automation_id, exc_info=True)
                continue
            if config:
                configs[automation_id] = config

        found = []
        for tuya_id, name, cloud_device, _local in wanted:
            hits = [
                (automation_id, str(config.get("alias") or automation_id),
                 count_references(config, cloud_device))
                for automation_id, config in configs.items()
            ]
            hits = [h for h in hits if h[2] > 0]
            if hits:
                found.append((tuya_id, name, sorted(hits, key=lambda h: h[1].lower())))
        return found

    def predecessor_of(tuya_id, mapping, store=None, chosen=None):
        """The Home Assistant device the converted one is taking over from.

        Usually tuya-local's twin from the Tuya integration. Where the device
        reached Home Assistant through some other cloud entirely, it is
        whichever device the owner picked -- remembered afterwards, so the
        question is asked once.
        """
        if (chosen or {}).get(tuya_id):
            return chosen[tuya_id]
        record = (store or ProvenanceStore(store_path)).get(tuya_id)
        if record and record.predecessor_device_id:
            return record.predecessor_device_id
        return mapping.get("tuya", "")

    def swap_plans(device_ids, predecessors=None):
        """(registry, plans, problems, questions) for the devices asked about.

        ``questions`` are devices that are converted and ready but whose
        predecessor we cannot work out -- they need a person to say which
        device this replaces before there is a plan to show.
        """
        registry = entity_registry()
        devices = device_map()
        entities = registry.list_entities()
        store = ProvenanceStore(store_path)
        registry_devices = {d["id"]: d for d in raw_device_registry()}
        local_ids = {
            (m or {}).get("tuya_local", "") for m in devices.values()
        } - {""}

        plans, problems, questions = [], [], []
        for tuya_id in device_ids:
            mapping = devices.get(tuya_id) or {}
            local_device_id = mapping.get("tuya_local")
            if not local_device_id:
                problems.append(
                    (tuya_id, "tuya-local has no device for this yet — convert it first")
                )
                continue

            cloud_device_id = predecessor_of(tuya_id, mapping, store, predecessors)
            if not cloud_device_id or cloud_device_id not in registry_devices:
                local_device = registry_devices.get(local_device_id) or {}
                questions.append((
                    tuya_id,
                    device_display_name(local_device) or tuya_id,
                    suggest_predecessors(
                        local_device,
                        registry_devices.values(),
                        exclude=local_ids,
                    ),
                ))
                continue

            plan = plan_swap(
                entities_for_device(entities, cloud_device_id),
                entities_for_device(entities, local_device_id),
            )
            if plan.is_empty and not plan.cloud_unmatched:
                problems.append((tuya_id, "nothing pairs up to swap"))
                continue
            plans.append((tuya_id, plan, cloud_device_id, local_device_id))
        return registry, plans, problems, questions

    scan_lock = threading.Lock()
    scan_cache: dict[str, Any] = {
        "at": 0.0,
        "devices": [],
        "running": False,
        "started": 0.0,
        # When the scan behind "devices" began. "at" alone cannot tell a
        # waiter whether the result predates its request.
        "scanned_from": 0.0,
        "error": None,
    }

    def lan_scan(force: bool = False, deep: bool = False):
        """Whatever the last scan found, starting a new one if it is due.

        A scan takes most of a minute, and doing it inline meant the first page
        load simply did not answer until it finished — indistinguishable from a
        hung request, with the browser's own spinner the only sign of life. So
        it runs on a thread and the page renders straight away, saying that a
        scan is in progress rather than pretending there is nothing to find.
        """
        if scan_seconds <= 0:
            return []
        fresh = (time.time() - scan_cache["at"]) < scan_cache_seconds
        if force or deep or (not fresh and not scan_cache["running"]):
            _start_scan(deep=deep)
        return scan_cache["devices"]

    def _start_scan(deep: bool = False) -> bool:
        """Kick off a scan unless one is already running. True if it started."""
        with scan_lock:
            if scan_cache["running"]:
                return False
            started = time.time()
            scan_cache.update(running=True, started=started, error=None)

        def run() -> None:
            try:
                devices = discovery_mod.scan(scan_seconds, force_subnet_scan=deep)
                with scan_lock:
                    scan_cache.update(devices=devices, at=time.time(), scanned_from=started)
            except discovery_mod.DiscoveryUnavailable:
                logger.warning("tinytuya not installed; skipping LAN scan")
                with scan_lock:
                    scan_cache["error"] = "tinytuya is not installed"
            except OSError:
                # No host network, or broadcast blocked. HA's discovery still works.
                logger.warning("LAN scan failed; keeping the last result", exc_info=True)
                with scan_lock:
                    scan_cache["error"] = "the network could not be scanned"
            except Exception as exc:
                logger.exception("LAN scan failed")
                with scan_lock:
                    scan_cache["error"] = str(exc)
            finally:
                with scan_lock:
                    scan_cache["running"] = False

        threading.Thread(target=run, name="tuya-lan-scan", daemon=True).start()
        return True

    def lan_scan_fresh(timeout: float | None = None) -> list:
        """The result of a scan that started after this call, waiting for it.

        :func:`lan_scan` hands back whatever the last scan found and refreshes
        in the background, which suits a page. It does not suit healing: a
        pass that compares tuya-local's entries against a scan from before the
        devices moved finds everything exactly where the entries say, and
        concludes nothing has drifted. That is how a power cut left a dozen
        devices dark: the pass an hour later read a scan from that morning.

        Raises :class:`ScanUnavailable` rather than fall back to an old result.
        """
        if scan_seconds <= 0:
            raise ScanUnavailable("LAN scanning is switched off")
        requested = time.time()
        deadline = requested + (timeout if timeout is not None else scan_seconds * 3 + 60)
        while True:
            with scan_lock:
                running = scan_cache["running"]
                scanned_from = scan_cache["scanned_from"]
                error = scan_cache["error"]
                devices = scan_cache["devices"]
                started = scan_cache["started"]
            if not running and scanned_from >= requested:
                return devices
            if not running and started >= requested and error:
                raise ScanUnavailable(error)
            if not running:
                _start_scan()
            if time.time() > deadline:
                raise ScanUnavailable("the scan did not finish in time")
            time.sleep(0.05)

    def discovery(force_scan: bool = False, deep: bool = False, fresh: bool = False):
        """(devices, flow_id_by_device_id, converted_ids).

        Home Assistant's discovery goes first so its flow ids survive the merge;
        the scan then refines each record with the protocol version, which HA's
        flow does not carry. ``fresh`` waits for a scan started now instead of
        accepting a cached one (see :func:`lan_scan_fresh`).
        """
        if use_broker():
            from_ha = ha_discovery.from_vomehome(instance_id, vomehome_token, api_url)
            converted = ha_discovery.converted_from_vomehome(
                instance_id, vomehome_token, api_url
            )
        else:
            from_ha = ha_discovery.from_home_assistant(ha_url or "", ha_token or "")
            try:
                converted = ha_discovery.converted_from_home_assistant(
                    ha_url or "", ha_token or ""
                )
            except Exception:
                logger.warning("could not read the device registry", exc_info=True)
                converted = set()

        # Home Assistant's discovery can hold the address of whatever forwarded
        # the broadcast rather than the device's own, so strip any address
        # several devices claim before the scan gets a chance to correct it.
        scanned = lan_scan_fresh() if fresh else lan_scan(force=force_scan, deep=deep)
        devices = merge_lan(drop_shared_addresses(from_ha), scanned)
        flows = {d.id: str(d.raw.get("flow_id") or "") for d in devices}
        return devices, flows, converted

    def page(body: str, subtitle: str = "", code: int = 200, refresh_seconds: int = 0):
        return (
            render_template_string(
                PAGE,
                body=body,
                subtitle=subtitle,
                refresh_seconds=refresh_seconds,
                version=__version__,
            ),
            code,
        )

    # ── login ──────────────────────────────────────────────────────────────

    @app.get("/login")
    def login_form():
        return page(
            '<div class="card" style="padding:1rem">'
            '<form method="post" action="' + url_for("login_start") + '">'
            "<p>Smart Life app &rarr; <b>Me</b> &rarr; gear &rarr; "
            "<b>Account and Security</b> &rarr; <b>User Code</b>.</p>"
            '<p><input name="user_code" placeholder="User Code" required '
            'style="padding:.5rem;border-radius:6px;border:1px solid var(--line)"> '
            "<button>Get QR code</button></p></form></div>",
            "Connect your Tuya account",
        )

    @app.post("/login")
    def login_start():
        user_code = (request.form.get("user_code") or "").strip()
        if not user_code:
            return redirect(url_for("login_form"))
        try:
            challenge = cloud_mod.request_qr(user_code)
        except cloud_mod.TuyaAuthError as exc:
            return page(f'<p class="err">{exc}</p><p><a href="{url_for("login_form")}">Try again</a></p>', "Login failed", 400)

        return page(
            f'<div class="card" style="padding:1rem;text-align:center">'
            f'<div class="qr">{_qr_svg(challenge.payload)}</div>'
            f"<p>Scan with Smart Life, then</p>"
            f'<form method="post" action="{url_for("login_finish")}">'
            f'<input type="hidden" name="user_code" value="{_esc(user_code)}">'
            f'<input type="hidden" name="token" value="{_esc(challenge.token)}">'
            f"<button>I have scanned it</button></form>"
            f'<p class="muted">The code expires after a couple of minutes.</p></div>',
            "Scan to connect",
        )

    @app.post("/login/finish")
    def login_finish():
        user_code = (request.form.get("user_code") or "").strip()
        token = (request.form.get("token") or "").strip()
        result = cloud_mod.poll_login(user_code, cloud_mod.QRChallenge(token=token))
        if result is None:
            return page(
                '<div class="note">Not scanned yet, or the code expired.</div>'
                '<p><a href="' + url_for("login_form") + '">Start again</a></p>',
                "Waiting for the scan",
                409,
            )
        cloud_mod.TuyaCloudSession(result, path=session_path).save()
        return redirect(url_for("index"))

    # ── status ─────────────────────────────────────────────────────────────

    @app.get("/")
    def index():
        if not os.path.exists(session_path):
            return redirect(url_for("login_form"))

        session = cloud_mod.TuyaCloudSession.load(session_path)
        cloud_devices = session.devices()
        if request.args.get("rescan") == "1":
            # Start it, then get the parameter out of the address bar. The
            # refresh below re-requests whatever URL the browser is on, so
            # leaving it there restarts the scan every six seconds for ever.
            lan_scan(force=True)
            return redirect(_u("index"))

        lan_devices, flows, converted = discovery()

        store = ProvenanceStore(store_path)
        rotated = store.record_cloud(cloud_devices, source=SMART_LIFE)
        cloud_devices = cloud_devices + stored_devices(
            store, {d.id for d in cloud_devices}
        )
        store.record_lan(lan_devices)
        store.save()

        result = reconcile(cloud_devices, lan_devices, already_converted=converted)
        with scan_lock:
            scanning = bool(scan_cache["running"])
            scan_error = scan_cache["error"]
            scan_started = scan_cache["started"]
        return page(
            _render_status(
                result,
                flows,
                rotated,
                scan_enabled=scan_seconds > 0,
                swapped=frozenset(
                    device_id
                    for device_id, record in store.devices.items()
                    if record.active_migration is not None
                ),
                scanning=scanning,
                scan_error=scan_error,
                scan_elapsed=int(time.time() - scan_started) if scanning else 0,
                unverifiable=store.unverifiable_keys(UNVERIFIED_KEY_SECONDS),
                needing_rename=devices_needing_a_rename(store),
                stale_automations=automations_pointing_at_cloud(store),
            ),
            f"{session.username or 'connected'} — {len(cloud_devices)} devices on the account",
            # While a scan runs the page is incomplete, so bring the answer to
            # the reader rather than making them guess when to press reload.
            refresh_seconds=6 if scanning else 0,
        )

    # ── conversion ─────────────────────────────────────────────────────────

    @app.post("/convert/confirm")
    def convert_confirm():
        """Say what is about to happen before anything happens.

        Conversion writes to Home Assistant, and the run is not all-or-nothing
        -- most devices need a type chosen part way through. Someone pressing
        a button labelled "Convert selected" deserves to know both of those
        before they press it, not after.
        """
        chosen = set(request.form.getlist("device"))
        if not chosen:
            # A bare redirect back to "/" here is indistinguishable from the
            # button doing nothing at all -- worth a line in the log, and a
            # page that says so, rather than a silent no-op.
            logger.info("convert/confirm posted with no device selected")
            return page(_render_confirm([]), "Nothing selected")

        lan_devices, _flows, converted = discovery()
        result = reconcile(cloud_inventory(), lan_devices, already_converted=converted)
        with_typed_addresses(result, request.form)
        picked = [m for m in result.matched if m.id in chosen]
        if not picked:
            logger.info(
                "convert/confirm posted %d device id(s) not found among matched "
                "devices: %s",
                len(chosen),
                ", ".join(sorted(chosen)),
            )

        return page(_render_confirm(picked), "Before we start")

    @app.post("/convert")
    def convert_start():
        """Phase one: submit keys, collect the type choices tuya-local wants."""
        chosen = set(request.form.getlist("device"))
        if not chosen:
            return redirect(url_for("index"))

        lan_devices, flows, converted = discovery()
        result = reconcile(cloud_inventory(), lan_devices, already_converted=converted)
        with_typed_addresses(result, request.form)

        # Addresses go stale.  Home Assistant's discovery remembers every
        # device it has ever heard and never expires the address, and a plain
        # UDP scan only refreshes the ones still shouting -- over a bridged
        # tunnel, several are not.  Handing tuya-local a dead address gets
        # "base: connection" back, which is true and useless.  So if anything
        # the user picked does not answer, go and find it properly first.
        if any(
            not reachable(m.lan.ip)
            for m in result.matched
            if m.id in chosen
        ):
            logger.info("a selected device did not answer; running a deep scan")
            lan_devices, flows, converted = discovery(force_scan=True, deep=True)
            result = reconcile(
                cloud_inventory(), lan_devices, already_converted=converted
            )
            with_typed_addresses(result, request.form)

        client = flow_client()

        pending, done, failed = [], [], []
        for matched in result.matched:
            if matched.id not in chosen:
                continue
            # Check the device actually answers before handing the address to
            # tuya-local.  Addresses come from a LAN scan and devices move, so
            # by the time someone ticks the box the address can be dead.
            # tuya-local reports that as "base: connection", which is accurate
            # and tells the owner nothing they can do about it.
            if not reachable(matched.lan.ip):
                failed.append((
                    matched,
                    f"no answer from {matched.lan.ip} on port {TUYA_LOCAL_PORT} — "
                    "the device is switched off, or it has moved to a different "
                    "address since it was found. Rescan and try again.",
                ))
                continue

            # No discovery flow -- never heard broadcast, or its flow already
            # used up -- is no reason to stop: open tuya-local's own setup, as
            # "Add integration" would, and answer it the same way.
            flow_id = flows.get(matched.id)
            opened_here = False
            if not flow_id:
                try:
                    flow_id = start_manual_flow(client)
                    opened_here = True
                except Exception as exc:
                    logger.warning("could not start a tuya-local setup for %s: %s", matched.id, exc)
                    failed.append((matched, str(exc)))
                    continue

            try:
                outcome = convert(client, matched, flow_id)
            except Exception as exc:
                logger.exception("conversion failed for %s", matched.id)
                if opened_here:
                    abandon_flow(client, flow_id)
                failed.append((matched, str(exc)))
                continue
            if outcome.status == "needs_type":
                pending.append((matched, flow_id, outcome))
            elif outcome.ok:
                done.append((matched, outcome))
            else:
                if opened_here:
                    abandon_flow(client, flow_id)
                failed.append((matched, outcome.message or "; ".join(outcome.errors.values())))

        return page(_render_convert(pending, done, failed), "Choose a device type")

    @app.post("/convert/finish")
    def convert_finish():
        """Phase two: submit the chosen types."""
        lan_devices, flows, converted = discovery()
        result = reconcile(cloud_inventory(), lan_devices, already_converted=converted)
        with_typed_addresses(result, request.form)
        client = flow_client()
        by_id = {m.id: m for m in result.matched}

        done, failed = [], []
        for key, device_type in request.form.items():
            if not key.startswith("type__") or not device_type:
                continue
            device_id = key[len("type__") :]
            matched = by_id.get(device_id)
            flow_id = request.form.get(f"flow__{device_id}") or flows.get(device_id)
            if matched is None or not flow_id:
                failed.append((device_id, "device is no longer pending"))
                continue
            try:
                outcome = convert(client, matched, flow_id, device_type=device_type)
            except Exception as exc:
                logger.exception("conversion failed for %s", device_id)
                failed.append((device_id, str(exc)))
                continue
            (done if outcome.ok else failed).append(
                (matched, outcome) if outcome.ok else (device_id, outcome.message)
            )

        rows = "".join(
            f'<tr><td>{_esc(m.cloud.name)}</td><td class="ok">converted</td>'
            f"<td><code>{_esc(o.title)}</code></td></tr>"
            for m, o in done
        ) + "".join(
            f'<tr><td><code>{_esc(str(d))}</code></td><td class="err">failed</td>'
            f"<td>{_esc(str(msg))}</td></tr>"
            for d, msg in failed
        )
        offer = ""
        if done:
            # Converting mints new entities; everything that referred to the
            # cloud ones is now pointing at a device nobody updates. Saying so
            # here is the difference between a finished job and half of one.
            offer = (
                '<div class="note"><b>Your automations do not know about these '
                "yet.</b> Converting created new entities, so automations, "
                "scripts and dashboards still point at the old cloud ones and "
                "will quietly stop working. Moving the ids across fixes that "
                "without editing any of them.</div>"
                '<form method="post" action="'
                + _u("swap_confirm")
                + '">'
                + "".join(
                    f'<input type="hidden" name="device" value="{_esc(m.id)}">'
                    for m, _o in done
                )
                + "<button>Move the entity ids across</button></form>"
            )

        return page(
            f'<div class="card wrap"><table><tr><th>device</th><th>result</th><th></th></tr>'
            f"{rows}</table></div>"
            f"{offer}"
            f'<p><a href="{_u("index")}">Back to status</a></p>',
            f"{len(done)} converted, {len(failed)} failed",
        )

    def _replacements() -> dict[str, str]:
        """Predecessor choices carried on the form, keyed by Tuya device id."""
        return {
            key[len("replaces__") :]: value
            for key, value in request.form.items()
            if key.startswith("replaces__") and value
        }

    @app.post("/swap/confirm")
    def swap_confirm():
        """Show exactly which id moves where, before anything moves.

        Converting mints new entities, so automations, scripts and dashboards
        still point at the cloud ones and quietly stop working. The repair is
        to give the local entity the id the cloud one had -- then nothing that
        references it needs changing at all.

        It is previewed rather than just done because it is not always wanted:
        a device converted by hand may already have a better id than the cloud
        ever gave it, and swapping would throw that away.
        """
        chosen = request.form.getlist("device")
        if not chosen:
            return redirect(_u("index"))

        _registry, plans, problems, questions = swap_plans(chosen, _replacements())
        return page(
            _render_swap_preview(plans, problems, questions), "Check before swapping"
        )

    @app.post("/swap")
    def swap_apply():
        chosen = request.form.getlist("device")
        if not chosen:
            return redirect(_u("index"))

        replacements = _replacements()
        store = ProvenanceStore(store_path)
        registry, plans, problems, questions = swap_plans(chosen, replacements)
        problems += [
            (tuya_id, "nobody said which device this replaces")
            for tuya_id, _name, _cands in questions
        ]

        # Pairings the person chose on the preview, keyed by cloud entity.
        choices = {
            key[len("pair__") :]: value
            for key, value in request.form.items()
            if key.startswith("pair__") and value
        }

        done, failed = [], list(problems)
        for tuya_id, plan, cloud_device_id, local_device_id in plans:
            # Remember the pairing before acting on it, so a predecessor the
            # owner had to name by hand is never asked for twice -- and so the
            # rename and the automation sweep can find it later.
            store.record_predecessor(tuya_id, cloud_device_id, local_device_id)
            # Only the choices this device was asked about. The form carries
            # every device's answers together, and handing one device another
            # device's choice makes it refuse a pairing that was never
            # addressed to it -- which showed up as a spurious "failed: no
            # longer needs a pairing" beside the move that had just worked.
            mine = {
                cloud_id: local_id
                for cloud_id, local_id in choices.items()
                if cloud_id in plan.cloud_unmatched
            }
            for cloud_id, why in add_manual_pairs(plan, mine).items():
                failed.append((cloud_id, why))
            try:
                results = apply_swap(registry, plan, store, tuya_id)
            except Exception as exc:
                logger.exception("swap failed for %s", tuya_id)
                failed.append((tuya_id, str(exc)))
                continue
            for result in results:
                (done if result.ok else failed).append(
                    (result.entity_id, result.detail)
                    if result.ok
                    else (result.entity_id, result.detail or "failed")
                )

            # The name follows the ids. Without this the cloud device keeps the
            # familiar name while the local one holds everything that matters,
            # which leaves two identically named devices in the picker.
            try:
                named = rename_devices(registry, store, tuya_id)
            except Exception as exc:
                logger.exception("could not rename devices for %s", tuya_id)
                failed.append((tuya_id, f"entity ids moved, but renaming failed: {exc}"))
            else:
                if named:
                    done.append((named, "device renamed"))

        store.save()
        return page(_render_swap_result(done, failed), "Entity ids moved")

    # ── Auto-heal ──────────────────────────────────────────────────────────

    heal_lock = threading.Lock()

    def _heal_once(reason: str = "scheduled", only: set[str] | None = None) -> int:
        """Re-sync any converted entry whose address, key or protocol moved.

        This has to run here rather than anywhere else: converting a device
        consumes its Home Assistant discovery flow, so a converted device is
        invisible to everything except a UDP scan on its own network. Run from
        outside, drift detection reports "nothing has drifted" for exactly the
        devices it exists to fix.

        ``only`` narrows the pass to those Tuya ids -- the devices that went
        dark -- and makes it cheap: it listens first, and touches Home
        Assistant only for the ones it actually hears. A device that is simply
        unplugged costs one passive scan per look.

        Returns how many entries were repaired. One pass at a time: the
        schedule and the outage watcher can both ask at once.
        """
        if not heal_lock.acquire(blocking=False):
            logger.debug("auto-heal: a pass is already running")
            return 0
        try:
            return _heal_pass(reason, only)
        finally:
            heal_lock.release()

    def _heal_pass(reason: str, only: set[str] | None = None) -> int:
        from .heal import (
            DirectOptionsFlowClient,
            HealError,
            detect_drift,
            entry_ids_for_devices,
            read_all_configured,
            repair,
        )

        if not (ha_url and ha_token):
            logger.warning("auto-heal needs a direct Home Assistant connection")
            return 0
        if not os.path.exists(session_path):
            logger.debug("auto-heal: not logged in yet")
            return 0

        # Vendor-account devices included: their key cannot be re-fetched
        # without the password, but their address and protocol drift like
        # anything else, and those are the parts healing can put right.
        try:
            if only is None:
                lan_devices, _flows, _converted = discovery(fresh=True)
            else:
                # Converted devices have no discovery flow left, so Home
                # Assistant's discovery adds nothing here: the scan alone.
                lan_devices = lan_scan_fresh()
        except ScanUnavailable as exc:
            # An old scan is worse than none: it says nothing has moved.
            logger.warning("auto-heal (%s) skipped: %s", reason, exc)
            return 0

        if only is not None:
            heard = {d.id for d in lan_devices if d.id in only and d.ip}
            if not heard:
                logger.debug(
                    "auto-heal (%s): none of the %d dark device(s) is broadcasting",
                    reason,
                    len(only),
                )
                return 0

        cloud_devices = cloud_inventory()
        store = ProvenanceStore(store_path)
        registry = ha_discovery.device_registry_direct(ha_url, ha_token)
        entry_ids = entry_ids_for_devices(registry)
        if only is not None:
            entry_ids = {k: v for k, v in entry_ids.items() if k in heard}
        client = DirectOptionsFlowClient(ha_url, ha_token)
        # Compare against what each entry actually holds, not the store: the
        # store has already been told every new address by the page's own
        # scans, so against it a moved device never looks moved.
        configured = read_all_configured(client, entry_ids)
        drifts = detect_drift(
            cloud_devices, lan_devices, store, entry_ids, configured=configured
        )
        if not drifts:
            logger.info("auto-heal (%s): nothing has drifted", reason)
            return 0

        repaired = 0
        for drift in drifts:
            try:
                repair(client, drift)
                repaired += 1
                logger.info(
                    "auto-heal (%s) repaired %s (%s)",
                    reason,
                    drift.name or drift.device_id,
                    drift.describe(),
                )
            except HealError as exc:
                logger.warning("auto-heal could not repair %s: %s", drift.device_id, exc)

        store.record_cloud(cloud_devices)
        store.record_lan(lan_devices)
        store.save()
        return repaired

    def _heal_loop() -> None:
        interval = max(heal_interval_hours, 0.25) * 3600
        # The first pass waits for a scan of its own, so it can start early.
        time.sleep(min(interval, 60))
        while True:
            try:
                _heal_once("scheduled")
            except Exception:
                logger.exception("auto-heal pass failed")
            time.sleep(interval)

    dark_cache: dict[str, Any] = {"ha_ids": frozenset(), "tuya_ids": set()}

    def _dark_devices() -> set[str]:
        """Tuya ids of converted devices Home Assistant can no longer reach.

        Runs every minute, so the registry -- hundreds of devices on a real
        house -- is only fetched when the set of dark devices changes.
        """
        from .heal import dark_device_ids, tuya_ids_for

        dark = frozenset(dark_device_ids(ha_url or "", ha_token or ""))
        if dark != dark_cache["ha_ids"]:
            registry = ha_discovery.device_registry_direct(ha_url, ha_token) if dark else []
            dark_cache.update(ha_ids=dark, tuya_ids=tuya_ids_for(registry, dark))
        return set(dark_cache["tuya_ids"])

    def _watch_once(trigger, now: float | None = None) -> bool:
        """Heal if devices have gone dark and it is time; True if a pass ran."""
        clock = time.time if now is None else (lambda: now)
        dark = _dark_devices()
        if not trigger.observe(dark, clock()):
            return False
        logger.info(
            "%d tuya-local device(s) unavailable; looking for them on the network",
            len(dark),
        )
        _heal_once("devices unavailable", only=dark)
        trigger.healed(clock())
        return True

    def _watch_loop() -> None:
        from .heal import OutageTrigger

        trigger = OutageTrigger(
            first_delay=OUTAGE_FIRST_DELAY, max_delay=OUTAGE_MAX_DELAY
        )
        while True:
            time.sleep(OUTAGE_POLL_SECONDS)
            try:
                _watch_once(trigger)
            except Exception:
                logger.debug("outage watch failed", exc_info=True)

    app.extensions["tuya_local_bridge"] = {
        "heal_once": _heal_once,
        "watch_once": _watch_once,
        "lan_scan_fresh": lan_scan_fresh,
    }

    if heal_interval_hours > 0:
        threading.Thread(target=_heal_loop, name="tuya-auto-heal", daemon=True).start()
        if ha_url and ha_token and scan_seconds > 0:
            threading.Thread(
                target=_watch_loop, name="tuya-outage-watch", daemon=True
            ).start()
        logger.info("auto-heal every %.2g h, and whenever devices go dark", heal_interval_hours)

    @app.get("/vendor")
    def vendor_form():
        from .vendor import VENDORS

        want = (request.args.get("vendor") or "").strip().lower()
        email_prefill = (request.args.get("email") or "").strip()
        options = "".join(
            '<option value="{}"{}>{}</option>'.format(
                _esc(key), " selected" if key == want else "", _esc(v.label)
            )
            for key, v in sorted(VENDORS.items())
        )
        return page(
            "<p>Plenty of &ldquo;not Tuya&rdquo; devices are Tuya hardware sold "
            "under another brand and paired in that brand&rsquo;s own app, which "
            "is a separate Tuya account. The Smart Life login cannot see them at "
            "all, so they show up as devices on your network that no account "
            "explains.</p>"
            '<div class="card" style="padding:1rem">'
            '<form method="post" action="' + _u("vendor_fetch") + '" '
            'data-working="Signing in —">'
            f"<p><label>Brand<br><select name=\"vendor\">{options}</select></label></p>"
            '<p><label>Account email<br><input name="email" type="email" required '
            f'value="{_esc(email_prefill)}" '
            'style="padding:.5rem;border-radius:6px;border:1px solid var(--line)">'
            "</label></p>"
            '<p><label>Password<br><input name="password" type="password" required '
            'style="padding:.5rem;border-radius:6px;border:1px solid var(--line)">'
            "</label></p>"
            '<p><label>Region <select name="region">'
            '<option value="eu">Europe</option><option value="us">Americas</option>'
            '<option value="cn">China</option><option value="in">India</option>'
            "</select></label> "
            '<label>Dialling code <input name="country_code" value="44" size="4" '
            'style="padding:.5rem;border-radius:6px;border:1px solid var(--line)">'
            "</label></p>"
            "<button>Fetch the keys</button></form></div>"
            '<p class="muted">The password is used once to sign in and is never '
            "stored. Only the device ids and keys are kept.</p>"
            f'<p><a href="{_u("index")}">Back to status</a></p>',
            "Devices from another brand",
        )

    @app.post("/vendor")
    def vendor_fetch():
        from .vendor import VendorApiError, VendorAuthError, fetch_devices

        brand = (request.form.get("vendor") or "").strip()
        email = (request.form.get("email") or "").strip()
        password = request.form.get("password") or ""
        region = (request.form.get("region") or "eu").strip()
        try:
            country_code = int(request.form.get("country_code") or 44)
        except ValueError:
            country_code = 44

        try:
            devices = fetch_devices(
                brand, email, password, region=region, country_code=country_code
            )
        except VendorAuthError as exc:
            return page(
                f'<div class="note"><b>That account was rejected:</b> {_esc(exc)}.<br>'
                "Use the brand&rsquo;s own app account, not your Tuya or Home "
                "Assistant login.</div>"
                f'<p><a href="{_u("vendor_form")}">Try again</a></p>',
                "Sign-in failed",
                400,
            )
        except VendorApiError as exc:
            return page(
                f'<div class="note"><b>Could not read that account:</b> {_esc(exc)}.<br>'
                "If it was created outside Europe, try another region."
                "</div>"
                f'<p><a href="{_u("vendor_form")}">Try again</a></p>',
                "Sign-in failed",
                400,
            )

        store = ProvenanceStore(store_path)
        rotated = store.record_cloud(devices, source=brand, account=email)
        store.save()

        rows = "".join(
            f"<tr><td>{_esc(d.name)}</td><td><code>{_esc(d.id)}</code></td>"
            f'<td class="muted">{"online" if d.online else "offline"}</td></tr>'
            for d in sorted(devices, key=lambda x: x.name.lower())
        )
        note = (
            f'<div class="note">The key changed for {len(rotated)} device(s) since '
            "last time. Any tuya-local entry using the old one is dead — heal or "
            "re-convert those.</div>"
            if rotated
            else ""
        )
        return page(
            f'<div class="card wrap"><table>'
            f"<tr><th>name</th><th>device id</th><th></th></tr>{rows}</table></div>"
            f"{note}"
            f'<p><a href="{_u("index")}">Back to status</a></p> — these are now '
            "matched against your network like any other device.",
            f"{len(devices)} devices on the {_esc(brand)} account",
        )

    @app.post("/rollback/confirm")
    def rollback_confirm():
        """Show what putting the ids back would do."""
        chosen = set(request.form.getlist("device"))
        store = ProvenanceStore(store_path)

        undoable, problems = [], []
        for tuya_id in sorted(chosen):
            record = store.get(tuya_id)
            live = [m for m in (record.migrations if record else []) if m.rolled_back_at is None]
            if not live:
                problems.append((tuya_id, "no id move on record to undo"))
                continue
            undoable.append((tuya_id, record.name or tuya_id, live))

        return page(_render_rollback_preview(undoable, problems), "Check before undoing")

    @app.post("/rollback")
    def rollback_apply():
        from .swap import rollback

        chosen = set(request.form.getlist("device"))
        if not chosen:
            return redirect(_u("index"))

        registry = entity_registry()
        store = ProvenanceStore(store_path)

        done, failed = [], []
        for tuya_id in sorted(chosen):
            try:
                results = rollback(registry, store, tuya_id)
            except Exception as exc:
                logger.exception("rollback failed for %s", tuya_id)
                failed.append((tuya_id, str(exc)))
                continue
            if not results:
                failed.append((tuya_id, "no id move on record to undo"))
            for result in results:
                (done if result.ok else failed).append((result.entity_id, result.detail))
        store.save()
        return page(_render_rollback_result(done, failed), "Entity ids put back")

    @app.post("/rename")
    def rename_apply():
        """Finish devices whose ids moved before names did."""
        registry = entity_registry()
        store = ProvenanceStore(store_path)

        done, failed = [], []
        for tuya_id, name in devices_needing_a_rename(store):
            try:
                renamed = rename_devices(registry, store, tuya_id)
            except Exception as exc:
                logger.exception("rename failed for %s", tuya_id)
                failed.append((name, str(exc)))
                continue
            if renamed:
                done.append((renamed, "device renamed"))
        store.save()
        return page(_render_swap_result(done, failed), "Device names moved")

    @app.post("/automations/confirm")
    def automations_confirm():
        store = ProvenanceStore(store_path)
        return page(
            _render_automations_preview(
                automations_pointing_at_cloud(store, force=True)
            ),
            "Check before repointing",
        )

    @app.post("/automations")
    def automations_apply():
        from .automations import rewrite_references

        configs_api = automation_store()
        if configs_api is None:
            return page(
                '<div class="note">Repointing automations needs a direct Home '
                "Assistant connection.</div>",
                "Cannot repoint",
                400,
            )

        store = ProvenanceStore(store_path)
        devices = device_map()
        done, failed = [], []

        for tuya_id, _name, hits in automations_pointing_at_cloud(store):
            mapping = devices.get(tuya_id) or {}
            cloud_device, local_device = mapping.get("tuya"), mapping.get("tuya_local")
            if not cloud_device or not local_device:
                continue
            for automation_id, alias, count in hits:
                try:
                    before = configs_api.get(automation_id)
                    if not before:
                        continue
                    configs_api.save(
                        automation_id,
                        rewrite_references(before, cloud_device, local_device),
                    )
                except Exception as exc:
                    logger.exception("could not repoint %s", automation_id)
                    failed.append((alias, str(exc)))
                    continue
                store.record_automation_rewrite(
                    tuya_id, automation_id, alias, count, before
                )
                done.append((alias, f"{count} reference(s) repointed"))
        store.save()
        return page(_render_swap_result(done, failed), "Automations repointed")

    @app.post("/resync")
    def resync_apply():
        """Push current address, key and protocol into an existing entry.

        Healing only acts where it can prove something moved. But a device can
        be plainly reachable and its tuya-local entry still refuse to load —
        an address recorded weeks ago, a key from before a re-pairing, a
        protocol the firmware changed — and then there is nothing to compare
        against because the entry is the only record of what it was told.
        Re-sending what we can see now costs nothing and fixes all three.
        """
        from .heal import Drift, HealError, entry_ids_for_devices, repair

        chosen = set(request.form.getlist("device"))
        if not chosen:
            return redirect(_u("index"))
        if not (ha_url and ha_token):
            return page(
                '<div class="note">Re-syncing needs a direct Home Assistant '
                "connection — the options-flow API is not routed through the "
                "relay.</div>",
                "Cannot re-sync",
                400,
            )

        store = ProvenanceStore(store_path)
        cloud_devices = {d.id: d for d in cloud_inventory()}
        lan_devices, _flows, _converted = discovery()
        seen = {d.id: d for d in lan_devices}
        entry_ids = entry_ids_for_devices(raw_device_registry())
        client = DirectOptionsFlowClient(ha_url, ha_token)

        done, failed = [], []
        for tuya_id in sorted(chosen):
            record = store.get(tuya_id)
            entry_id = entry_ids.get(tuya_id, "")
            if not entry_id:
                failed.append((tuya_id, "no tuya-local entry to update"))
                continue
            device = cloud_devices.get(tuya_id)
            lan = seen.get(tuya_id)
            drift = Drift(
                device_id=tuya_id,
                name=(device.name if device else "") or (record.name if record else ""),
                entry_id=entry_id,
                known_ip=record.last_lan_ip if record else "",
                known_key=record.local_key if record else "",
                current_ip=lan.ip if lan else "",
                current_version=lan.version if lan else "",
                current_key=device.local_key if device else "",
            )
            if not (drift.current_ip or drift.known_ip):
                failed.append((drift.name or tuya_id, "no address known for it"))
                continue
            try:
                repair(client, drift)
            except HealError as exc:
                failed.append((drift.name or tuya_id, str(exc)))
                continue
            done.append(
                (drift.name or tuya_id, f"re-sent {drift.current_ip or drift.known_ip}")
            )

        store.record_lan(lan_devices)
        store.save()
        return page(_render_swap_result(done, failed), "Re-synced")

    return app


def stored_devices(store: ProvenanceStore, known: set[str]) -> list:
    """Devices whose keys came from a vendor app rather than this session.

    A LEDVANCE or SYLVANIA account is a separate Tuya account the Smart Life
    login cannot see, so without this its devices stay in the unexplained
    bucket for ever, which is the one thing the reconciliation is meant to
    empty.
    """
    from .models import CloudDevice

    return [
        CloudDevice(
            id=record.device_id,
            name=record.name or record.device_id,
            local_key=record.local_key,
            product_id=record.product_id,
            category=record.category,
        )
        for record in store.devices.values()
        if record.local_key and record.device_id not in known
    ]



def _render_swap_questions(questions) -> str:
    """Ask which device each converted one replaces.

    Only reached where nothing joins the two sides automatically, which in
    practice means the device came into Home Assistant through a different
    cloud than the one holding its key — a LEDVANCE bulb arriving via
    SmartThings, say. Its own list is ranked by name, because the name is all
    the two representations have in common.
    """
    rows = []
    for tuya_id, name, candidates in questions:
        options = "".join(
            f'<option value="{_esc(str(d.get("id") or ""))}">'
            f'{_esc(device_display_name(d))}</option>'
            for d in candidates
        )
        rows.append(
            f"<tr><td>{_esc(name)}<br><code>{_esc(tuya_id)}</code></td>"
            f'<td class="muted">replaces</td>'
            f'<td><select name="replaces__{_esc(tuya_id)}">'
            '<option value="">nothing — it is new</option>'
            f"{options}</select></td></tr>"
        )
    return (
        '<div class="note"><b>Which device is this replacing?</b> Nothing in '
        "Home Assistant links these two: the bulb reached Home Assistant "
        "through a different cloud than the one holding its key, so they "
        "share no id — only, usually, a name. Pick the one it replaces and "
        "its entity ids can move across. The answer is remembered.</div>"
        '<form method="post" action="' + _u("swap_confirm") + '">'
        + "".join(
            f'<input type="hidden" name="device" value="{_esc(t)}">'
            for t, _n, _c in questions
        )
        + '<div class="card wrap"><table>'
        "<tr><th>converted device</th><th></th><th>existing device</th></tr>"
        + "".join(rows)
        + "</table></div><button>Show what would move</button></form>"
    )


def _render_swap_preview(plans, problems, questions=()) -> str:
    """What the swap would do, device by device, and what it needs asking.

    Everything lives in one form so a pairing chosen here travels with the
    button that applies it.
    """
    parts: list[str] = [
        '<form method="post" action="' + _u("swap_apply") + '" '
        'data-working="Moving entity ids —">'
    ]

    any_pairs = False
    any_choices = False
    notes: list[str] = []

    for tuya_id, plan, cloud_device_id, _local_device_id in plans:
        parts.append(f'<input type="hidden" name="device" value="{_esc(tuya_id)}">')
        parts.append(
            f'<input type="hidden" name="replaces__{_esc(tuya_id)}" '
            f'value="{_esc(cloud_device_id)}">'
        )

        if plan.pairs:
            any_pairs = True
            rows = "".join(
                f"<tr><td><code>{_esc(pair.local_entity_id)}</code></td>"
                f'<td class="muted">becomes</td>'
                f"<td><code>{_esc(pair.cloud_entity_id)}</code></td></tr>"
                for pair in plan.pairs
            )
            parts.append(
                f'<div class="card wrap"><table>'
                f"<tr><th>local entity</th><th></th><th>takes this id</th></tr>"
                f"{rows}</table></div>"
            )

        # Anything the matcher would not guess at becomes a question.
        undecided = [
            (entity_id, candidates_for(plan, entity_id))
            for entity_id in plan.cloud_unmatched
        ]
        askable = [(e, c) for e, c in undecided if c]
        stranded = [e for e, c in undecided if not c]

        if askable:
            any_choices = True
            rows = "".join(
                f"<tr><td><code>{_esc(entity_id)}</code></td>"
                f'<td class="muted">taken over by</td><td>'
                f'<select name="pair__{_esc(entity_id)}">'
                '<option value="">leave it on the cloud</option>'
                + "".join(
                    f'<option value="{_esc(c)}">{_esc(c)}</option>' for c in cands
                )
                + "</select></td></tr>"
                for entity_id, cands in askable
            )
            parts.append(
                '<div class="note"><b>These need you to decide.</b> The two '
                "integrations name them differently, and guessing could put a "
                "switch on the wrong relay — so pick the local entity that "
                "matches, or leave it alone.</div>"
                f'<div class="card wrap"><table>'
                f"<tr><th>cloud entity</th><th></th><th>local entity</th></tr>"
                f"{rows}</table></div>"
            )

        if stranded:
            notes.append(
                '<div class="note"><b>Left on the cloud.</b> These have no local '
                "counterpart at all, so anything using them still goes through "
                "Tuya:<br>"
                + "<br>".join(f"<code>{_esc(e)}</code>" for e in stranded)
                + "</div>"
            )

    if any_pairs or any_choices:
        parts.insert(
            1,
            "<p>The local entity takes the id the cloud one had, so anything "
            "referring to it keeps working untouched. The cloud entity is "
            "renamed with a <code>_cloud</code> suffix and disabled.</p>",
        )
        parts.append("<button>Move the ids</button>")
    parts.append("</form>")
    parts.extend(notes)

    if questions:
        parts.append(_render_swap_questions(questions))

    if not (any_pairs or any_choices or questions):
        # Nothing can be done, but why is worth saying: a device whose cloud
        # entities have no local counterpart is a different situation from one
        # that is already swapped, and the notes are the only thing that says
        # which this is.
        parts = notes or ['<div class="note">Nothing to swap.</div>']
    elif questions and not (any_pairs or any_choices):
        parts = [_render_swap_questions(questions), *notes]

    if problems:
        parts.append(
            '<h2>Cannot swap</h2><div class="card wrap"><table>'
            + "".join(
                f"<tr><td><code>{_esc(str(d))}</code></td>"
                f'<td class="muted">{_esc(str(why))}</td></tr>'
                for d, why in problems
            )
            + "</table></div>"
        )

    parts.append(f'<p><a href="{_u("index")}">Back to status</a></p>')
    return "".join(parts)


def _render_automations_preview(found) -> str:
    """Which automations still point at the disabled cloud device."""
    if not found:
        return (
            '<div class="note">No automation refers to a converted device by '
            "device. Anything using these devices does so by entity, which the "
            "id move already carried across.</div>"
            f'<p><a href="{_u("index")}">Back to status</a></p>'
        )

    parts = [
        "<p>These target the <em>device</em> rather than an entity. A device "
        "reference is an internal id that no rename can follow, so they are "
        "still pointing at the cloud device the conversion disabled — running "
        "as scheduled and doing nothing.</p>"
    ]
    for _tuya_id, name, hits in found:
        rows = "".join(
            f"<tr><td>{_esc(alias)}</td>"
            f'<td class="muted">{count} reference{"s" if count != 1 else ""}</td></tr>'
            for _automation_id, alias, count in hits
        )
        parts.append(
            f"<h2>{_esc(name)}</h2>"
            f'<div class="card wrap"><table>'
            f"<tr><th>automation</th><th></th></tr>{rows}</table></div>"
        )
    parts.append(
        '<div class="note">Each automation is saved whole before it is changed, '
        "so this can be put back exactly as it was.</div>"
        '<form method="post" action="' + _u("automations_apply") + '" '
        'data-working="Repointing —"><button>Point them at the local device</button>'
        "</form>"
        f'<p><a href="{_u("index")}">Back to status</a></p>'
    )
    return "".join(parts)


def _render_rollback_preview(undoable, problems) -> str:
    """What undoing an id move would restore."""
    parts: list[str] = []

    if undoable:
        rows = "".join(
            f"<tr><td>{_esc(name)}</td>"
            f"<td><code>{_esc(m.cloud_entity_id)}</code></td>"
            f'<td class="muted">goes back to</td>'
            f"<td><code>{_esc(m.local_entity_id_original or '?')}</code></td></tr>"
            for _tuya_id, name, migrations in undoable
            for m in migrations
        )
        parts.append(
            "<p>The local entity returns to the id tuya-local gave it, and the "
            "cloud entity takes its own id back and is re-enabled. Anything "
            "referring to that id will be talking to the cloud again.</p>"
            f'<div class="card wrap"><table>'
            f"<tr><th>device</th><th>entity</th><th></th><th>returns to</th></tr>"
            f"{rows}</table></div>"
            '<form method="post" action="' + _u("rollback_apply") + '" '
            'data-working="Putting ids back —">'
            + "".join(
                f'<input type="hidden" name="device" value="{_esc(tuya_id)}">'
                for tuya_id, _name, _m in undoable
            )
            + "<button>Put the ids back</button></form>"
        )

    if problems:
        parts.append(
            '<h2>Nothing to undo</h2><div class="card wrap"><table>'
            + "".join(
                f"<tr><td><code>{_esc(str(d))}</code></td>"
                f'<td class="muted">{_esc(str(why))}</td></tr>'
                for d, why in problems
            )
            + "</table></div>"
        )

    if not parts:
        parts.append('<div class="note">Nothing to undo.</div>')
    parts.append(f'<p><a href="{_u("index")}">Back to status</a></p>')
    return "".join(parts)


def _render_rollback_result(done, failed) -> str:
    rows = "".join(
        f"<tr><td><code>{_esc(str(e))}</code></td>"
        f'<td class="ok">put back</td><td class="muted">{_esc(str(d))}</td></tr>'
        for e, d in done
    ) + "".join(
        f"<tr><td><code>{_esc(str(e))}</code></td>"
        f'<td class="err">failed</td><td class="muted">{_esc(str(d))}</td></tr>'
        for e, d in failed
    )
    return (
        f'<div class="card wrap"><table>'
        f"<tr><th>entity</th><th>result</th><th></th></tr>{rows}</table></div>"
        f'<p><a href="{_u("index")}">Back to status</a></p>'
    )


def _render_swap_result(done, failed) -> str:
    rows = "".join(
        f"<tr><td><code>{_esc(str(e))}</code></td>"
        f'<td class="ok">moved</td><td class="muted">{_esc(str(d))}</td></tr>'
        for e, d in done
    ) + "".join(
        f"<tr><td><code>{_esc(str(e))}</code></td>"
        f'<td class="err">failed</td><td class="muted">{_esc(str(d))}</td></tr>'
        for e, d in failed
    )
    note = (
        '<div class="note">Every move is recorded and can be undone with '
        "<code>tuya-local-bridge rollback</code>.</div>"
        if done
        else ""
    )
    return (
        f'<div class="card wrap"><table>'
        f"<tr><th>entity</th><th>result</th><th></th></tr>{rows}</table></div>"
        f"{note}"
        f'<p><a href="{_u("index")}">Back to status</a></p>'
    )


# ── rendering helpers ──────────────────────────────────────────────────────


# Paths as they are without ingress. The render helpers below are unit-tested
# directly, with no application around them, and that is worth keeping: their
# job is HTML, not routing. So ask Flask for the URL when there is a request
# to ask about, and fall back to the plain path when there is not.
_PLAIN_PATHS = {
    "index": "/",
    "login_form": "/login",
    "login_start": "/login",
    "login_finish": "/login/finish",
    "convert_confirm": "/convert/confirm",
    "convert_start": "/convert",
    "convert_finish": "/convert/finish",
    "swap_confirm": "/swap/confirm",
    "automations_confirm": "/automations/confirm",
    "automations_apply": "/automations",
    "rename_apply": "/rename",
    "resync_apply": "/resync",
    "rollback_confirm": "/rollback/confirm",
    "rollback_apply": "/rollback",
    "vendor_form": "/vendor",
    "vendor_fetch": "/vendor",
    "swap_apply": "/swap",
}


def _u(endpoint: str, **values: Any) -> str:
    try:
        return url_for(endpoint, **values)
    except RuntimeError:
        path = _PLAIN_PATHS[endpoint]
        if values:
            path += "?" + "&".join(f"{k}={v}" for k, v in values.items())
        return path


def _esc(value: Any) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _typed_address(value: str) -> str:
    """A private IPv4 address someone typed for a device, or "" if it is not one."""
    import ipaddress

    try:
        address = ipaddress.IPv4Address((value or "").strip())
    except ValueError:
        return ""
    return str(address) if address.is_private else ""


def with_typed_addresses(result, form) -> None:
    """Move cloud-only devices the user gave an address for into ``matched``.

    "Not discovered" means only that nothing heard the device broadcast: it may
    be on another subnet or VLAN, or just quiet. If the owner knows where it
    is, that plus the key we already hold is all tuya-local needs. The address
    travels with every form after this one as ``addr__<id>``.
    """
    keep = []
    for cloud in result.cloud_only:
        address = _typed_address(form.get(f"addr__{cloud.id}", ""))
        if address and cloud.convertible:
            result.matched.append(
                MatchedDevice(
                    cloud=cloud,
                    lan=LanDevice(id=cloud.id, ip=address, raw={"typed": True}),
                )
            )
        else:
            keep.append(cloud)
    result.cloud_only = keep
    result.matched.sort(key=lambda m: m.cloud.name.lower())


def _addr_field(m) -> str:
    """Carry a typed address on to the next form."""
    if not (m.lan.raw or {}).get("typed"):
        return ""
    return f'<input type="hidden" name="addr__{_esc(m.id)}" value="{_esc(m.lan.ip)}">'


def _render_status(
    result,
    flows: dict[str, str],
    rotated: list[str],
    *,
    scan_enabled: bool = False,
    swapped: frozenset[str] = frozenset(),
    scanning: bool = False,
    scan_error: str | None = None,
    scan_elapsed: int = 0,
    unverifiable: dict | None = None,
    needing_rename: list | None = None,
    stale_automations: list | None = None,
) -> str:
    parts: list[str] = []

    counts = result.counts
    parts.append(
        '<div class="counts">'
        f'<span class="pill"><b>{counts["matched"]}</b> ready</span>'
        f'<span class="pill"><b>{counts["converted"]}</b> already local</span>'
        f'<span class="pill"><b>{counts["cloud_only"]}</b> not discovered</span>'
        f'<span class="pill"><b>{counts["lan_only"]}</b> unexplained</span>'
        "</div>"
    )

    if scanning:
        # The counter matters: a still "Scanning..." with no number is what a
        # hung page looks like, which is the complaint this replaces.
        parts.append(
            '<div class="note"><div class="scanning">'
            '<div class="spinner"></div>'
            f"<div>Scanning the network for devices — {scan_elapsed}s. "
            "The list below is what we know so far; it will fill in on its own."
            "</div></div></div>"
        )
    elif scan_error:
        parts.append(
            f'<div class="note"><b>The network scan failed:</b> {_esc(scan_error)}.<br>'
            "Home Assistant's own discovery is still being used, so devices it "
            "has already seen are listed; devices already converted may be "
            "missing.</div>"
        )
    elif scan_enabled:
        parts.append(
            f'<p><a href="{_u("index")}?rescan=1">Rescan the network</a> '
            '<span class="muted">(runs in the background; the page updates '
            "itself)</span></p>"
        )

    for (source, account), records in sorted((unverifiable or {}).items()):
        # A vendor key is read once and never re-read, so we cannot tell a
        # working one from a rotated one. Say so, and make asking cheap.
        names = ", ".join(_esc(r.name or r.device_id) for r in records[:6])
        more = f" and {len(records) - 6} more" if len(records) > 6 else ""
        parts.append(
            '<div class="note"><b>These keys cannot be checked from here.</b> '
            f"{names}{more} came from a {_esc(source)} account, and nothing "
            "re-reads it — so if one of those devices is re-paired its key "
            "changes and the only symptom is the device going quiet.<br>"
            f'<a href="{_u("vendor_form")}?vendor={_esc(source)}'
            + (f"&email={_esc(account)}" if account else "")
            + '">Sign in again to refresh them</a>.</div>'
        )

    if stale_automations:
        total = sum(len(hits) for _id, _name, hits in stale_automations)
        parts.append(
            '<div class="note"><b>Some automations still point at the cloud '
            f"device.</b> {total} automation{'s' if total != 1 else ''} target a "
            "converted device by device rather than by entity, and a device "
            "reference is an id no rename can follow — so they run and do "
            "nothing.<br>"
            '<form method="post" action="' + _u("automations_confirm") + '">'
            "<button>Show me which</button></form></div>"
        )

    if needing_rename:
        # Automations can target a device as well as an entity, and a device
        # reference survives no rename -- so this is about the picker being
        # legible, not about anything being repaired.
        names = ", ".join(_esc(n) for _id, n in needing_rename[:6])
        more = f" and {len(needing_rename) - 6} more" if len(needing_rename) > 6 else ""
        parts.append(
            '<div class="note"><b>Device names have not followed.</b> '
            f"{names}{more} had their entity ids moved before this add-on could "
            "rename devices, so the cloud device still holds the familiar name "
            "and two identical entries sit in every picker.<br>"
            '<form method="post" action="' + _u("rename_apply") + '" '
            'data-working="Renaming —"><button>Move the device names too</button>'
            "</form></div>"
        )

    if rotated:
        parts.append(
            '<div class="note"><b>Local key changed</b> for '
            f"{_esc(', '.join(rotated))}. Any existing tuya-local entry for those "
            "devices is now dead and must be re-created.</div>"
        )

    if result.matched:
        no_flow = [m for m in result.matched if not flows.get(m.id)]
        rows = "".join(
            f'<tr><td><input type="checkbox" name="device" value="{_esc(m.id)}"'
            + (
                ' title="Home Assistant has no discovery flow for this one, so '
                'the bridge will start tuya-local\'s setup itself."'
                if not flows.get(m.id)
                else ""
            )
            + "></td>"
            f"<td>{_esc(m.cloud.name)}</td>"
            f"<td><code>{_esc(m.lan.ip)}</code>"
            + (' <span class="muted">(set up by hand)</span>' if not flows.get(m.id) else "")
            + "</td>"
            f"<td><code>{_esc(m.id)}</code></td>"
            f'<td class="muted">{_esc(m.cloud.category)}</td></tr>'
            for m in result.matched
        )
        if no_flow:
            names = ", ".join(_esc(m.cloud.name) for m in no_flow[:6])
            more = f" and {len(no_flow) - 6} more" if len(no_flow) > 6 else ""
            parts.append(
                '<div class="note"><b>Not discovered by tuya-local:</b> '
                f"{names}{more}. Home Assistant has no discovery flow for "
                "them, so the bridge starts tuya-local&rsquo;s own setup "
                "instead, the way &ldquo;Add integration&rdquo; would, and "
                "fills it in with the address and key it already has.</div>"
            )
        parts.append(
            '<h2>Ready to convert</h2><form method="post" action="' + _u("convert_confirm") + '">'
            f'<div class="card wrap"><table>'
            f"<tr><th></th><th>name</th><th>address</th><th>device id</th><th>type</th></tr>"
            f"{rows}</table></div>"
            "<button>Convert selected&hellip;</button></form>"
        )

    if result.converted:
        parts.append(
            "<h2>Already on tuya-local</h2>"
            '<p class="muted">Converted earlier. If their entity ids were never '
            "moved across, anything referring to them is still pointing at the "
            "cloud entity.</p>"
            '<form method="post" action="' + _u("swap_confirm") + '">'
            '<div class="card wrap"><table>'
            "<tr><th></th><th>name</th><th>device id</th><th></th></tr>"
            + "".join(
                f'<tr><td><input type="checkbox" name="device" '
                f'value="{_esc(c.id)}"></td>'
                f"<td>{_esc(c.name)}</td>"
                f"<td><code>{_esc(c.id)}</code></td>"
                f'<td class="muted">'
                + ("ids moved" if c.id in swapped else ("online" if c.online else "offline"))
                + "</td></tr>"
                for c in result.converted
            )
            + "</table></div>"
            + "<button>Move the entity ids across</button>"
            + ' <button formaction="'
            + _u("resync_apply")
            + '" data-working="Re-syncing —">Re-sync with tuya-local</button>'
            + (
                ' <button formaction="'
                + _u("rollback_confirm")
                + '">Undo an id move</button>'
                if any(c.id in swapped for c in result.converted)
                else ""
            )
            + "</form>"
        )

    if result.cloud_only:
        # Not heard on this network is not the same as not convertible: a
        # device on another subnet or VLAN never reaches the scan, but if the
        # owner knows its address, the key we hold is all tuya-local needs.
        typable = [c for c in result.cloud_only if c.convertible]
        rows = "".join(
            "<tr><td>"
            + (
                f'<input type="checkbox" name="device" value="{_esc(c.id)}">'
                if c.convertible
                else ""
            )
            + f"</td><td>{_esc(c.name)}</td><td>"
            + (
                f'<input name="addr__{_esc(c.id)}" inputmode="decimal" '
                'placeholder="192.168.1.x" size="14" '
                'pattern="\\d{1,3}(\\.\\d{1,3}){3}" '
                f'aria-label="Address of {_esc(c.name)}">'
                if c.convertible
                else '<span class="muted">no local key</span>'
            )
            + f"</td><td><code>{_esc(c.id)}</code></td>"
            f'<td class="muted">{"online" if c.online else "offline"}</td></tr>'
            for c in result.cloud_only
        )
        parts.append(
            "<h2>In your account, not discovered</h2>"
            '<p class="muted">Offline, on another subnet, or not local-capable. '
            + (
                "If you know where one is (your router&rsquo;s device list "
                "will say), tick it, type its address, and it converts like "
                "any other."
                if typable
                else ""
            )
            + "</p>"
            + (
                '<form method="post" action="' + _u("convert_confirm") + '">'
                if typable
                else ""
            )
            + '<div class="card wrap"><table>'
            "<tr><th></th><th>name</th><th>address</th><th>device id</th><th></th></tr>"
            + rows
            + "</table></div>"
            + ("<button>Convert at these addresses&hellip;</button></form>" if typable else "")
        )

    if result.lan_only:
        parts.append(
            "<h2>On the network, not in your account</h2>"
            '<p class="muted">Tuya hardware this account cannot see. Most often '
            "these are sold under another brand (LEDVANCE and many others) and "
            "paired in that brand&rsquo;s own app, which is a separate Tuya "
            "account; sometimes they have simply been reset.</p>"
            f'<p><a href="{_u("vendor_form")}">Sign in to another brand&rsquo;s '
            "account</a> to fetch their keys as well.</p>"
            '<div class="card wrap"><table>'
            + "".join(
                f"<tr><td><code>{_esc(d.ip)}</code></td><td><code>{_esc(d.id)}</code></td></tr>"
                for d in result.lan_only
            )
            + "</table></div>"
        )

    return "".join(parts)


def _render_confirm(picked) -> str:
    """What will happen, and what is still to be decided."""
    if not picked:
        return (
            '<p class="err">Nothing selected.</p>'
            f'<p><a href="{_u("index")}">Back</a></p>'
        )

    rows = "".join(
        f"<tr><td>{_esc(m.cloud.name)}</td><td><code>{_esc(m.lan.ip)}</code></td>"
        f'<td class="muted">{_esc(m.cloud.category)}</td></tr>'
        for m in picked
    )
    count = len(picked)
    plural = "device" if count == 1 else "devices"
    hidden = "".join(
        f'<input type="hidden" name="device" value="{_esc(m.id)}">' + _addr_field(m)
        for m in picked
    )

    return (
        f"<h2>About to convert {count} {plural}</h2>"
        f'<div class="card wrap"><table>'
        "<tr><th>name</th><th>address</th><th>type</th></tr>"
        f"{rows}</table></div>"
        '<div class="card" style="padding:1rem">'
        "<h3>What happens now</h3>"
        "<ul>"
        "<li>Each device is added to <b>tuya-local</b> in Home Assistant, "
        "using the key from your Tuya account. It then works over your own "
        "network, with no cloud in the way.</li>"
        "<li>Devices are done one at a time. If one fails the rest still go "
        "ahead, and you will get a line explaining each failure.</li>"
        "<li>Nothing is removed. Your existing Tuya integration and its "
        "entities stay exactly as they are until you choose to remove "
        "them.</li>"
        "</ul>"
        "<h3>What you may still be asked</h3>"
        "<ul>"
        "<li><b>Device type.</b> tuya-local often cannot tell a dimmer from a "
        "switch, so the next screen may ask you to pick one per device. It "
        "puts its best guess first. Nothing is written for those devices "
        "until you choose.</li>"
        "<li><b>A device that has moved.</b> If one does not answer, we look "
        "for it again before giving up, which takes a minute or so.</li>"
        "</ul>"
        "<p class=\"muted\">Entity names and history are not changed by this "
        "step.</p>"
        "</div>"
        f'<form method="post" action="{_u("convert_start")}" '
        'data-working="Converting\u2026" data-slow>' + hidden +
        "<button>Yes, convert them</button></form>"
        f'<p><a href="{_u("index")}">Cancel</a></p>'
    )


def _render_convert(pending, done, failed) -> str:
    parts: list[str] = []

    if done:
        parts.append(
            '<div class="card wrap"><table><tr><th>converted straight away</th><th></th></tr>'
            + "".join(
                f"<tr><td>{_esc(m.cloud.name)}</td><td><code>{_esc(o.title)}</code></td></tr>"
                for m, o in done
            )
            + "</table></div>"
        )

    if pending:
        rows = "".join(
            f"<tr><td>{_esc(m.cloud.name)}</td><td>"
            f'<input type="hidden" name="flow__{_esc(m.id)}" value="{_esc(flow_id)}">'
            + _addr_field(m)
            + f'<select name="type__{_esc(m.id)}">'
            + "".join(f"<option>{_esc(opt)}</option>" for opt in outcome.type_options)
            + "</select></td></tr>"
            for m, flow_id, outcome in pending
        )
        parts.append(
            '<p>tuya-local could not tell what these are. Best guess is listed first.</p>'
            '<form method="post" action="' + _u("convert_finish")
            + '" data-working="Finishing\u2026">'
            f'<div class="card wrap"><table><tr><th>device</th><th>type</th></tr>{rows}</table></div>'
            "<button>Finish conversion</button></form>"
        )

    if failed:
        parts.append(
            '<h2>Failed</h2><div class="card wrap"><table>'
            + "".join(
                f"<tr><td>{_esc(m.cloud.name if hasattr(m, 'cloud') else m)}</td>"
                f'<td class="err">{_esc(msg)}</td></tr>'
                for m, msg in failed
            )
            + "</table></div>"
        )

    if not parts:
        parts.append('<div class="note">Nothing to do.</div>')

    parts.append('<p><a href="' + _u("index") + '">Back to status</a></p>')
    return "".join(parts)


def _qr_svg(payload: str, scale: int = 6) -> str:
    """Render the login QR as inline SVG.

    Inline rather than a data: URI so it survives the strictest ingress CSP.
    """
    try:
        import qrcode
    except ImportError:
        return f"<p>Install <code>qrcode</code> to display this.</p><p><code>{_esc(payload)}</code></p>"

    qr = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_L)
    qr.add_data(payload)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    size = len(matrix) * scale

    squares = "".join(
        f'<rect x="{x * scale}" y="{y * scale}" width="{scale}" height="{scale}"/>'
        for y, row in enumerate(matrix)
        for x, cell in enumerate(row)
        if cell
    )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
        f'viewBox="0 0 {size} {size}" role="img" aria-label="Tuya login QR code">'
        f'<rect width="{size}" height="{size}" fill="#fff"/>'
        f'<g fill="#000">{squares}</g></svg>'
    )
