import logging
import zlib
from pathlib import Path

import esphome.codegen as cg
import esphome.config_validation as cv
import esphome.final_validate as fv
from esphome import automation
from esphome.components import binary_sensor, ble_client, esp32_ble_tracker
from esphome.const import (
    CONF_ESPHOME,
    CONF_ID,
    CONF_PLATFORMIO_OPTIONS,
    CONF_MAC_ADDRESS,
    CONF_ON_CONNECT,
    CONF_ON_DISCONNECT,
    KEY_CORE,
    KEY_FRAMEWORK_VERSION,
)
from esphome.core import CORE, ID as CoreID

_LOGGER = logging.getLogger(__name__)

CONF_AUTO_CONNECT = "auto_connect"

DEPENDENCIES = ["esp32_ble_tracker", "api"]
AUTO_LOAD = ["binary_sensor", "esp32_ble_client"]
MULTI_CONF = True

CONF_BLE_CLIENT_ID = "ble_client_id"
CONF_BRIDGE_GENERATED_ID = "bridge_generated_id"
CONF_COORD_GENERATED_ID = "coord_generated_id"
CONF_CONNECTED_SENSOR = "connected"
CONF_NOTIFY_THROTTLE = "notify_throttle_ms"
CONF_BRIDGE_ID = "bridge_id"
CONF_FRIENDLY_NAME = "friendly_name"
CONF_AREA = "area"

philips_sonicare_ns = cg.esphome_ns.namespace("philips_sonicare")
PhilipsSonicare = philips_sonicare_ns.class_(
    "PhilipsSonicare",
    ble_client.BLEClientNode,
    cg.Component,
)
PhilipsSonicareStandalone = philips_sonicare_ns.class_(
    "PhilipsSonicareStandalone",
    cg.Component,
)
SonicareBridge = philips_sonicare_ns.class_(
    "SonicareBridge",
    cg.Component,
)
SonicareCoordinator = philips_sonicare_ns.class_("SonicareCoordinator")
SonicareConnectTrigger = philips_sonicare_ns.class_(
    "SonicareConnectTrigger", automation.Trigger.template()
)
SonicareDisconnectTrigger = philips_sonicare_ns.class_(
    "SonicareDisconnectTrigger", automation.Trigger.template()
)

# Shared optional fields for both modes (type-agnostic — declare_id added per mode)
_BASE_SCHEMA = cv.Schema(
    {
        cv.GenerateID(CONF_BRIDGE_GENERATED_ID): cv.declare_id(SonicareBridge),
        cv.GenerateID(CONF_COORD_GENERATED_ID): cv.declare_id(SonicareCoordinator),
        cv.Optional(CONF_BRIDGE_ID, default=""): cv.string,
        cv.Optional(CONF_FRIENDLY_NAME, default=""): cv.string,
        cv.Optional(CONF_AREA, default=""): cv.string,
        cv.Optional(CONF_NOTIFY_THROTTLE, default=500): cv.positive_int,
        cv.Optional(CONF_CONNECTED_SENSOR): binary_sensor.binary_sensor_schema(
            device_class="connectivity",
        ),
        # Triggers fire on the Coordinator's ready/disconnect callbacks, so they
        # work in both modes. Mode A's external `ble_client.on_connect` fires on
        # raw GAP-connect (before service discovery), which is too early for
        # subscribe()/read() — these triggers fire on `ready` instead.
        cv.Optional(CONF_ON_CONNECT): automation.validate_automation(single=True),
        cv.Optional(CONF_ON_DISCONNECT): automation.validate_automation(single=True),
    }
).extend(cv.COMPONENT_SCHEMA)

# Mode A: external ble_client (backward compatible) — Worker is PhilipsSonicare.
_EXTERNAL_SCHEMA = _BASE_SCHEMA.extend(
    {
        cv.GenerateID(): cv.declare_id(PhilipsSonicare),
        cv.Required(CONF_BLE_CLIENT_ID): cv.use_id(ble_client.BLEClient),
    }
)

# Mode B: standalone client — Worker IS the BLE client (BLEClientBase subclass)
_INTERNAL_SCHEMA = (
    _BASE_SCHEMA.extend(esp32_ble_tracker.ESP_BLE_DEVICE_SCHEMA)
    .extend(
        {
            cv.GenerateID(): cv.declare_id(PhilipsSonicareStandalone),
            cv.Optional(CONF_MAC_ADDRESS): cv.mac_address,
            cv.Optional(CONF_AUTO_CONNECT): cv.boolean,
        }
    )
)


def _internal_set_defaults(config):
    # Without mac_address, the bridge would auto-pair with the first Sonicare
    # in range — risky in mixed Direct-BLE/ESP setups or multi-brush households.
    # So auto_connect defaults to false unless the user explicitly targets one
    # device via mac_address (or opts in by setting auto_connect: true).
    if CONF_AUTO_CONNECT not in config:
        config[CONF_AUTO_CONNECT] = CONF_MAC_ADDRESS in config
    return config


_INTERNAL_VALIDATOR = cv.All(_INTERNAL_SCHEMA, _internal_set_defaults)


def _validate_config(config):
    # Route to the appropriate schema based on the user's keys before any
    # schema runs. Previously this used cv.Any(_EXTERNAL_SCHEMA, _INTERNAL_VALIDATOR),
    # but nested schemas with deferred-ID generation (e.g. binary_sensor_schema
    # inside `connected:`) pollute cv.Any's backtracking — when Mode A's
    # validation attempt fires the deferred declare_id, Mode B can no longer
    # be entered cleanly and cv.Any reports Mode A's error verbatim.
    #
    # Explicit routing avoids backtracking entirely: presence of `ble_client_id`
    # selects Mode A, absence selects Mode B. Each schema then runs exactly
    # once against a fresh config dict.
    if CONF_BLE_CLIENT_ID in config:
        return _EXTERNAL_SCHEMA(config)
    return _INTERNAL_VALIDATOR(config)


CONFIG_SCHEMA = _validate_config

# ESP-IDF versions whose bundled Bluedroid stack crashes (LoadProhibited in
# bta_gattc_cache_save) when bluetooth_proxy's persistent GATT service cache
# is enabled and a Sonicare's service discovery runs. Fixed upstream in
# ESP-IDF 5.5.5 and 6.0.2 (esp-idf commit d4f3517, see esphome#15783).
_IDF_FIX_5 = cv.Version(5, 5, 5)
_IDF_6 = cv.Version(6, 0, 0)
_IDF_FIX_6 = cv.Version(6, 0, 2)

_warned_patched_build = False

# ESP-IDF releases whose Bluetooth stack forgets a bond after the first
# reconnect (espressif/esp-idf#19286): 5.5.6 (default of ESPHome 2026.10/11)
# and 6.1.1 (default of ESPHome 2026.12). ESP-IDF 5.5.7 and the 6.1 branch
# after 6.1.1 carry the fix. Building is still allowed — a bridge without
# paired devices works — but the warning names the fix. The integration raises
# a matching repair issue once such a bridge reports in.
_IDF_BOND_LOSS = (cv.Version(5, 5, 6), cv.Version(6, 1, 1))
_IDF_BOND_LOSS_URL = (
    "https://github.com/mtheli/philips_sonicare_ble/blob/master/esphome/KNOWN_ISSUES.md"
    "#esp-bridge-loses-pairings-with-esp-idf-556"
)
_warned_idf_bond_loss = False


# Every chip but the original ESP32 resolves rotating peer addresses in the
# controller, which ESPHome does not set up (no local privacy). Brushes with a
# rotating address (Series 7100) then pair but never reconnect. Which brush the
# bridge will serve is unknown at build time, so this is a hint, not an error;
# the firmware logs an error once such a bond actually happens.
_ROTATING_ADDRESS_URL = (
    "https://github.com/mtheli/philips_sonicare_ble/blob/master/esphome/KNOWN_ISSUES.md"
    "#brushes-with-a-rotating-address-stop-reconnecting-on-newer-esp32-chips"
)
_HOST_RESOLUTION_FLAG = "-DCONFIG_BT_BLE_RPA_SUPPORTED=0"
_warned_controller_resolution = False


def _warn_controller_address_resolution(full):
    global _warned_controller_resolution
    if _warned_controller_resolution:
        return
    from esphome.components.esp32 import get_esp32_variant
    from esphome.components.esp32.const import VARIANT_ESP32

    variant = get_esp32_variant()
    if variant == VARIANT_ESP32:
        return
    build_flags = (full.get("esphome") or {}).get("build_flags") or []
    if _HOST_RESOLUTION_FLAG in [str(f).strip() for f in build_flags]:
        return
    _warned_controller_resolution = True
    _LOGGER.warning(
        "philips_sonicare: %s resolves rotating Bluetooth addresses in the "
        "controller. Brushes with a rotating address (e.g. Series 7100) pair "
        "but do not reconnect on this chip unless the build moves address "
        "resolution to the host:\n\n"
        "esphome:\n"
        "  build_flags:\n"
        "    - " + _HOST_RESOLUTION_FLAG + "\n\n"
        "Details: %s",
        variant,
        _ROTATING_ADDRESS_URL,
    )


def _esphome_wraps_bond_keys(idf_version):
    """True if ESPHome links its own workaround for the bond loss (esphome#22559).

    ESPHome 2026.11+ wraps the affected Bluedroid functions, but only with the
    native ESP-IDF toolchain and not on Windows. Mirrors the condition in
    esp32_ble that sets USE_ESP32_BLE_BLUEDROID_BOND_KEYS; older ESPHome has
    no _drops_bond_keys and no toolchain switch.
    """
    try:
        from esphome.components.esp32_ble import _drops_bond_keys
        from esphome.helpers import IS_WINDOWS
    except ImportError:
        return False
    return (
        bool(getattr(CORE, "using_toolchain_esp_idf", False))
        and not IS_WINDOWS
        and _drops_bond_keys(idf_version)
    )


def _warn_idf_bond_loss():
    global _warned_idf_bond_loss
    if _warned_idf_bond_loss:
        return
    if not CORE.is_esp32 or CORE.target_framework != "esp-idf":
        return
    idf_version = CORE.data[KEY_CORE][KEY_FRAMEWORK_VERSION]
    if idf_version not in _IDF_BOND_LOSS:
        return
    if _esphome_wraps_bond_keys(idf_version):
        return
    _warned_idf_bond_loss = True
    _LOGGER.warning(
        "\n"
        "**************************************************************\n"
        "philips_sonicare: ESP-IDF %s LOSES PAIRINGS AFTER THE FIRST RECONNECT\n"
        "**************************************************************\n"
        "This build uses ESP-IDF %s. Its Bluetooth stack forgets a paired\n"
        "device after the first disconnect, until the ESP restarts.\n"
        "ESPHome 2026.11 and newer work around it when building with the\n"
        "native ESP-IDF toolchain (the default) on Linux or macOS. This\n"
        "build does not (PlatformIO toolchain or Windows), so pin the\n"
        "ESP-IDF version instead (PlatformIO: 5.5.5, it rejects 5.5.7):\n"
        "\n"
        "esp32:\n"
        "  framework:\n"
        "    type: esp-idf\n"
        "    version: 5.5.7\n"
        "\n"
        "Details: %s",
        idf_version,
        idf_version,
        _IDF_BOND_LOSS_URL,
    )


# From ESP-IDF 5.5.6 and 6.1.1 on, Bluedroid lets the build decide whether a
# failed encryption deletes the stored bond (default: yes). One failure can be a
# weak link, and a brush with a rotating address is lost with its bond, so the
# bridge turns that off and decides itself. Older releases always delete it.
_KEEP_BOND_OPTION = "CONFIG_BT_BLE_SMP_REMOVE_BOND_ON_PAIR_FAIL_AS_CENTRAL"


def _has_keep_bond_option(idf_version):
    return (
        cv.Version(5, 5, 6) <= idf_version < cv.Version(6, 0, 0)
        or idf_version >= cv.Version(6, 1, 1)
    )


def _keep_bond_on_failure():
    """Keep bonds after a failed encryption; a value set in the YAML wins."""
    if not CORE.is_esp32 or CORE.target_framework != "esp-idf":
        return
    if not _has_keep_bond_option(CORE.data[KEY_CORE][KEY_FRAMEWORK_VERSION]):
        return
    from esphome.components.esp32 import add_idf_sdkconfig_option

    framework = (CORE.config.get("esp32") or {}).get("framework") or {}
    if _KEEP_BOND_OPTION in (framework.get("sdkconfig_options") or {}):
        return
    add_idf_sdkconfig_option(_KEEP_BOND_OPTION, False)


def _extra_scripts_patch_bluedroid(full_config):
    """True if the build applies the bluedroid_null_fix.py pre-build patch."""
    pio_options = full_config.get(CONF_ESPHOME, {}).get(CONF_PLATFORMIO_OPTIONS) or {}
    scripts = pio_options.get("extra_scripts") or []
    if isinstance(scripts, str):
        scripts = [scripts]
    return any("bluedroid_null_fix" in str(s) for s in scripts)


def _final_validate(config):
    global _warned_patched_build

    full = fv.full_config.get()

    # SonicareBridge registers its HA services via CustomAPIDevice
    # (register_service) and pushes events via fire_homeassistant_event. Since
    # ESPHome 2025.7.0 both code paths are compiled in only when the matching
    # api flags are set — otherwise the build fails inside the api headers with
    # no reference to this component, leaving the user to guess. The bridge is
    # instantiated in every mode, so the flags are unconditionally required.
    api = full.get("api") or {}
    missing = [
        flag
        for flag in ("custom_services", "homeassistant_services")
        if not api.get(flag, False)
    ]
    if missing:
        raise cv.Invalid(
            f"philips_sonicare requires "
            f"{' and '.join(f'`{f}: true`' for f in missing)} under `api:` "
            f"(required since ESPHome 2025.7.0). Without "
            f"{'them' if len(missing) > 1 else 'it'} the bridge cannot register "
            f"its services and the build fails in the api headers. Add:\n\n"
            f"api:\n  custom_services: true\n  homeassistant_services: true"
        )

    # target_framework (not the removed CORE.using_esp_idf) — works on both
    # pre- and post-2026.7 ESPHome. On Arduino, KEY_FRAMEWORK_VERSION holds
    # the Arduino core version, so the ESP-IDF comparison below would be
    # meaningless — skip (the component requires esp-idf anyway).
    if not CORE.is_esp32 or CORE.target_framework != "esp-idf":
        return config

    _warn_idf_bond_loss()
    _warn_controller_address_resolution(full)

    # The crashing code path is only compiled in when Bluedroid's NVS service
    # cache (CONFIG_BT_GATTC_CACHE_NVS_FLASH) is enabled. Two ways to get there:
    # bluetooth_proxy with cache_services (its default), or setting the
    # sdkconfig option directly for faster reconnects.
    proxy = full.get("bluetooth_proxy")
    proxy_cache = bool(proxy) and proxy.get("cache_services", True)
    sdkconfig = (
        full.get("esp32", {}).get("framework", {}).get("sdkconfig_options") or {}
    )
    manual_cache = str(
        sdkconfig.get("CONFIG_BT_GATTC_CACHE_NVS_FLASH", "n")
    ).strip().strip('"').lower() in ("y", "yes", "true", "1")
    if not proxy_cache and not manual_cache:
        return config

    idf_version = CORE.data[KEY_CORE][KEY_FRAMEWORK_VERSION]
    if idf_version >= _IDF_FIX_5 and not (_IDF_6 <= idf_version < _IDF_FIX_6):
        return config

    if _extra_scripts_patch_bluedroid(full):
        # The pre-build patch guards the crash path; allow but note it is
        # obsolete once the build moves to a fixed ESP-IDF.
        if not _warned_patched_build:
            _warned_patched_build = True
            _LOGGER.warning(
                "philips_sonicare: building against ESP-IDF %s with the "
                "bluedroid_null_fix.py patch. The fix ships with ESP-IDF 5.5.5 "
                "(ESPHome 2026.7.1) — once updated, the patch can be removed.",
                idf_version,
            )
        return config

    trigger = (
        "bluetooth_proxy (its default cache_services: true)"
        if proxy_cache
        else "CONFIG_BT_GATTC_CACHE_NVS_FLASH under sdkconfig_options"
    )
    remedy = (
        "set `bluetooth_proxy: cache_services: false`"
        if proxy_cache
        else "remove `CONFIG_BT_GATTC_CACHE_NVS_FLASH` from sdkconfig_options"
    )
    raise cv.Invalid(
        f"This config enables Bluedroid's persistent GATT service cache via "
        f"{trigger}, which crashes on ESP-IDF {idf_version}: the cache-save "
        f"path (bta_gattc_cache_save) hits a NULL pointer during Sonicare "
        f"service discovery and the device enters a reboot loop. Fixed "
        f"upstream in ESP-IDF 5.5.5 / 6.0.2 (esphome#15783). Either update "
        f"ESPHome to >= 2026.7.1 (bundles ESP-IDF 5.5.5), or {remedy}, or "
        f"apply the `esphome/bluedroid_null_fix.py` pre-build patch from this "
        f"repository via `platformio_options: extra_scripts:`."
    )


FINAL_VALIDATE_SCHEMA = _final_validate

_instance_count = 0


async def to_code(config):
    global _instance_count
    _instance_count += 1

    # Single source of truth for the bridge firmware version: the VERSION file
    # next to this component. Baked into the binary as a compile define so the
    # ESP reports it at runtime (ble_get_info), and read by the HA integration's
    # update entity from GitHub — bump the file, no integration release needed.
    version = (Path(__file__).parent / "VERSION").read_text(encoding="utf-8").strip()
    # Pass the bare string — ESPHome's add_define runs the value through
    # safe_exp()/StringLiteral, which already wraps it in C quotes. Adding our
    # own quotes here would double-quote it (the macro would expand to the
    # literal string including the quote characters).
    cg.add_define("PHILIPS_SONICARE_BRIDGE_VERSION", version)

    _keep_bond_on_failure()

    bridge_id = config[CONF_BRIDGE_ID]
    if _instance_count > 1 and not bridge_id:
        raise cv.Invalid(
            "bridge_id is required when using multiple philips_sonicare instances."
        )

    # Per-instance log tag — every ESP_LOG call routes through it so multi-bridge
    # log streams are unambiguous and `logger:` can filter per bridge.
    log_tag = f"philips_sonicare.{bridge_id}" if bridge_id else "philips_sonicare"

    # Coordinator (plain C++ object — owns BLE/GATT logic, no Component lifecycle)
    coord_var = cg.new_Pvariable(config[CONF_COORD_GENERATED_ID])
    cg.add(coord_var.set_notify_throttle(config[CONF_NOTIFY_THROTTLE]))
    cg.add(coord_var.set_log_tag(log_tag))

    # Bridge (SonicareBridge) — HA service registration, event firing, sensors
    bridge_var = cg.new_Pvariable(config[CONF_BRIDGE_GENERATED_ID])
    await cg.register_component(bridge_var, config)
    cg.add(bridge_var.set_bridge_id(bridge_id))
    cg.add(bridge_var.set_friendly_name(config[CONF_FRIENDLY_NAME]))
    cg.add(bridge_var.set_area(config[CONF_AREA]))
    cg.add(bridge_var.set_log_tag(log_tag))
    cg.add(bridge_var.set_coordinator(coord_var))
    cg.add(coord_var.set_bridge(bridge_var))

    if CONF_CONNECTED_SENSOR in config:
        sens = await binary_sensor.new_binary_sensor(config[CONF_CONNECTED_SENSOR])
        cg.add(bridge_var.set_connected_sensor(sens))

    if CONF_BLE_CLIENT_ID in config:
        # ESPHome's ble_client component does not emit USE_BLE_CLIENT itself,
        # so the Mode A class in philips_sonicare.h needs us to set it when
        # the user's YAML has wired up Mode A (the schema's cv.use_id
        # already guarantees a `ble_client:` block exists at this point).
        cg.add_define("USE_BLE_CLIENT")
        # Mode A: PhilipsSonicare worker as BLEClientNode of an external ble_client
        var = cg.new_Pvariable(config[CONF_ID])
        await cg.register_component(var, config)
        cg.add(var.set_coordinator(coord_var))
        cg.add(var.set_log_tag(log_tag))
        await ble_client.register_ble_node(var, config)
    else:
        # Mode B: PhilipsSonicareStandalone — extends BLEClientBase directly,
        # eliminates the dummy ble_client: block requirement.
        var = cg.new_Pvariable(config[CONF_ID])
        await cg.register_component(var, config)
        cg.add(var.set_coordinator(coord_var))
        cg.add(var.set_log_tag(log_tag))

        pref_ns = zlib.crc32(config[CONF_ID].id.encode())
        cg.add(var.set_pref_namespace(pref_ns))

        if CONF_MAC_ADDRESS in config:
            cg.add(var.set_address(config[CONF_MAC_ADDRESS].as_hex))
        cg.add(var.set_auto_connect(config[CONF_AUTO_CONNECT]))

        await esp32_ble_tracker.register_client(var, config)

    # Triggers (both modes) — hook into the Coordinator's ready/disconnect
    # callbacks, which fire after service discovery completes. The user
    # automation gets two named variables: `mac` (brush BLE address) and
    # `bridge_id` (the YAML bridge_id of the slot that fired, "" for single).
    trigger_args = [(cg.std_string, "mac"), (cg.std_string, "bridge_id")]
    if CONF_ON_CONNECT in config:
        trigger_id = CoreID(
            f"{config[CONF_ID].id}_on_connect_trigger",
            is_declaration=True,
            type=SonicareConnectTrigger,
        )
        trigger = cg.new_Pvariable(trigger_id, coord_var)
        await automation.build_automation(
            trigger, trigger_args, config[CONF_ON_CONNECT]
        )

    if CONF_ON_DISCONNECT in config:
        trigger_id = CoreID(
            f"{config[CONF_ID].id}_on_disconnect_trigger",
            is_declaration=True,
            type=SonicareDisconnectTrigger,
        )
        trigger = cg.new_Pvariable(trigger_id, coord_var)
        await automation.build_automation(
            trigger, trigger_args, config[CONF_ON_DISCONNECT]
        )
