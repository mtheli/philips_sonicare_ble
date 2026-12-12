#include "coordinator.h"
#include "bridge.h"
#include "esphome/core/log.h"
#include "esphome/core/helpers.h"
// ESPHome 2026.5 moved the heap-allocating helpers (format_hex, ...) to
// alloc_helpers.h; helpers.h stops re-exporting them in 2026.11.
#if __has_include("esphome/core/alloc_helpers.h")
#include "esphome/core/alloc_helpers.h"
#endif
#include "esphome/core/version.h"
#include "esp_system.h"
#include "esp_bt_main.h"
#include "sdkconfig.h"
#include "soc/soc_caps.h"

#include <cstring>

namespace espbt = esphome::esp32_ble_tracker;

namespace esphome {
namespace philips_sonicare {

static const char *const TAG = "philips_sonicare";

// ── helpers ──────────────────────────────────────────────────────────────────

static espbt::ESPBTUUID parse_uuid(const std::string &uuid_str) {
  // Short form: 4 hex chars → 16-bit UUID, 8 hex chars → 32-bit UUID.
  // Longer strings (e.g. "477ea600-a260-11e4-ae37-0002a5d50001") go to from_raw.
  if (uuid_str.length() == 4 || uuid_str.length() == 8) {
    char *endp = nullptr;
    unsigned long val = strtoul(uuid_str.c_str(), &endp, 16);
    if (endp == uuid_str.c_str() || *endp != '\0') {
      // File-scope function — falls back to the static TAG since there's no
      // SonicareCoordinator instance to read log_tag_ from here.
      ESP_LOGW(TAG, "Invalid hex UUID '%s' — falling back to raw", uuid_str.c_str());
      return espbt::ESPBTUUID::from_raw(uuid_str);
    }
    return uuid_str.length() == 4
        ? espbt::ESPBTUUID::from_uint16(static_cast<uint16_t>(val))
        : espbt::ESPBTUUID::from_uint32(static_cast<uint32_t>(val));
  }
  return espbt::ESPBTUUID::from_raw(uuid_str);
}

// Parse "AA:BB:CC:DD:EE:FF" into a 6-byte BDA. Returns true on success.
// File-scope helper so unpair() can use the persistent bond_address_ string
// as the source of truth instead of parent_->get_remote_bda() (unreliable
// during teardown — zero when not connected, stale when disconnect already
// in flight).
// Whether Bluedroid hands address resolution to a resolving list in the
// controller. It does on every chip but the original ESP32 (ESP-IDF 5.1+ hides
// the Kconfig option there); -DCONFIG_BT_BLE_RPA_SUPPORTED=0 moves it back to
// the host, as on the original ESP32.
#if defined(CONFIG_BT_BLE_RPA_SUPPORTED)
#define SONICARE_CONTROLLER_RPA_LIST CONFIG_BT_BLE_RPA_SUPPORTED
#elif defined(SOC_BLE_DEVICE_PRIVACY_SUPPORTED) && SOC_BLE_DEVICE_PRIVACY_SUPPORTED
#define SONICARE_CONTROLLER_RPA_LIST 1
#else
#define SONICARE_CONTROLLER_RPA_LIST 0
#endif

// "host": the host resolves rotating peer addresses and connects to the
// current one. "ctrl": the controller resolves them, which it only does with
// local privacy on — a brush bonded under a rotating address will not
// reconnect (esphome/KNOWN_ISSUES.md). "ctrl_priv": local privacy is on.
static const char *address_resolution_mode() {
#if SONICARE_CONTROLLER_RPA_LIST
  esp_bd_addr_t own_addr;
  uint8_t own_type = BLE_ADDR_TYPE_PUBLIC;
  if (esp_ble_gap_get_local_used_addr(own_addr, &own_type) == ESP_OK &&
      own_type != BLE_ADDR_TYPE_PUBLIC)
    return "ctrl_priv";
  return "ctrl";
#else
  return "host";
#endif
}

static const char *const ROTATING_ADDRESS_ISSUE_URL =
    "https://github.com/mtheli/philips_sonicare_ble/blob/master/esphome/KNOWN_ISSUES.md"
    "#brushes-with-a-rotating-address-stop-reconnecting-on-newer-esp32-chips";

static bool parse_mac_to_bda(const std::string &mac, uint8_t out[6]) {
  if (mac.length() != 17)
    return false;
  auto hex_nibble = [](char c) -> int {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
  };
  for (int i = 0; i < 6; i++) {
    int hi_pos = i * 3;
    int lo_pos = hi_pos + 1;
    if (i < 5 && mac[hi_pos + 2] != ':')
      return false;
    int h = hex_nibble(mac[hi_pos]);
    int l = hex_nibble(mac[lo_pos]);
    if (h < 0 || l < 0)
      return false;
    out[i] = (uint8_t)((h << 4) | l);
  }
  return true;
}

void SonicareCoordinator::emit_(const std::string &event_type,
                                  const std::map<std::string, std::string> &data) {
  if (this->bridge_ != nullptr)
    this->bridge_->fire_event(event_type, data);
}

void SonicareCoordinator::emit_status_(const std::string &status,
                                        std::map<std::string, std::string> extra) {
  extra["status"] = status;
  extra["mac"] = this->get_device_mac();
  this->emit_(EVENT_STATUS, extra);
}

void SonicareCoordinator::emit_data_(const std::string &uuid,
                                      const std::string &payload,
                                      const std::string &error) {
  std::map<std::string, std::string> data = {
      {"uuid", uuid},
      {"payload", payload},
      {"mac", this->get_device_mac()},
  };
  if (!error.empty())
    data["error"] = error;
  this->emit_(EVENT_DATA, data);
}

void SonicareCoordinator::log_conn_params_if_changed_() {
  if (this->parent_ == nullptr || !this->connected_)
    return;
  esp_gap_conn_params_t p;
  if (esp_ble_get_current_conn_params(this->parent_->get_remote_bda(), &p) !=
      ESP_OK)
    return;
  if (p.interval == this->last_conn_interval_units_)
    return;
  this->last_conn_interval_units_ = p.interval;
  ESP_LOGI(this->log_tag_.c_str(),
           "Conn params now: interval=%u ms latency=%u timeout=%u ms",
           (unsigned) (p.interval * 125 / 100), (unsigned) p.latency,
           (unsigned) (p.timeout * 10));
}

void SonicareCoordinator::apply_smp_params_() {
  // LE Secure Connections pairing parameters.
  // Models that don't need bonding (e.g. DiamondClean) will simply
  // skip the pairing handshake.  Models that require bonding (e.g.
  // ExpertClean, HX991M) negotiate the best supported level.
  uint8_t auth_req = 0x2D;  // Bond(1) | MITM(4) | SC(8) | CT2(0x20)
  esp_ble_io_cap_t io_cap = ESP_IO_CAP_IO;  // DisplayYesNo
  uint8_t key_size = 16;
  uint8_t init_key = ESP_BLE_ENC_KEY_MASK | ESP_BLE_ID_KEY_MASK;
  uint8_t rsp_key = ESP_BLE_ENC_KEY_MASK | ESP_BLE_ID_KEY_MASK;

  esp_ble_gap_set_security_param(ESP_BLE_SM_AUTHEN_REQ_MODE,
                                  &auth_req, sizeof(auth_req));
  esp_ble_gap_set_security_param(ESP_BLE_SM_IOCAP_MODE,
                                  &io_cap, sizeof(io_cap));
  esp_ble_gap_set_security_param(ESP_BLE_SM_MAX_KEY_SIZE,
                                  &key_size, sizeof(key_size));
  esp_ble_gap_set_security_param(ESP_BLE_SM_SET_INIT_KEY,
                                  &init_key, sizeof(init_key));
  esp_ble_gap_set_security_param(ESP_BLE_SM_SET_RSP_KEY,
                                  &rsp_key, sizeof(rsp_key));
  ESP_LOGD(this->log_tag_.c_str(), "SMP parameters applied (auth=0x%02X, io_cap=%d)", auth_req, io_cap);
}

void SonicareCoordinator::refresh_bond_status_() {
  // Look up bond_address_ in the ESP-IDF bond NVS. The bond list is
  // GLOBAL across all BLE clients on this chip; we must filter to bonds
  // whose bd_addr matches *our* identity, otherwise a sibling brush's
  // bond would falsely flip peer_is_bonded_ to true.
  this->peer_is_bonded_ = false;
  if (this->bond_address_.empty()) {
    this->peer_identity_.clear();
    return;
  }
  uint8_t our_bda[6] = {0};
  if (!parse_mac_to_bda(this->bond_address_, our_bda)) {
    ESP_LOGW(this->log_tag_.c_str(),
             "Cannot parse identity '%s' for bond lookup",
             this->bond_address_.c_str());
    return;
  }
  int total = esp_ble_get_bond_device_num();
  if (total <= 0) {
    this->peer_identity_.clear();
    return;
  }
  auto *list = (esp_ble_bond_dev_t *) malloc(sizeof(esp_ble_bond_dev_t) * total);
  if (list == nullptr)
    return;
  esp_err_t err = esp_ble_get_bond_device_list(&total, list);
  if (err == ESP_OK) {
    for (int i = 0; i < total; i++) {
      if (memcmp(list[i].bd_addr, our_bda, 6) == 0) {
        this->peer_is_bonded_ = true;
        this->update_peer_identity_(list[i]);
        break;
      }
    }
  }
  free(list);
  if (!this->peer_is_bonded_)
    this->peer_identity_.clear();
  ESP_LOGD(this->log_tag_.c_str(), "Bond status for %s: %s (identity %s)",
           this->bond_address_.c_str(),
           this->peer_is_bonded_ ? "bonded" : "not bonded",
           this->peer_identity_or_bond_().c_str());
}

static void fnv1a_(uint32_t &h, const uint8_t *data, size_t len) {
  for (size_t i = 0; i < len; i++) {
    h ^= data[i];
    h *= 16777619u;
  }
}

uint32_t SonicareCoordinator::bond_key_fp_(const uint8_t *bda) const {
  int total = esp_ble_get_bond_device_num();
  if (total <= 0)
    return 0;
  auto *list = (esp_ble_bond_dev_t *) malloc(sizeof(esp_ble_bond_dev_t) * total);
  if (list == nullptr)
    return 0;
  uint32_t h = 0;
  if (esp_ble_get_bond_device_list(&total, list) == ESP_OK) {
    for (int i = 0; i < total; i++) {
      if (memcmp(list[i].bd_addr, bda, 6) != 0)
        continue;
      const auto &k = list[i].bond_key;
      h = 2166136261u;
      fnv1a_(h, k.penc_key.ltk, sizeof(k.penc_key.ltk));
      fnv1a_(h, k.penc_key.rand, sizeof(k.penc_key.rand));
      fnv1a_(h, (const uint8_t *) &k.penc_key.ediv, sizeof(k.penc_key.ediv));
      if (h == 0)
        h = 1;
      break;
    }
  }
  free(list);
  return h;
}

uint32_t SonicareCoordinator::bond_key_fp_for_link_(const uint8_t *link_bda) const {
  // The bond is filed under bond_address_, which differs from the link
  // address for a brush with a rotating address. Look there first, at
  // connect and at AUTH_CMPL alike, so both fingerprints are comparable.
  uint8_t bond_bda[6];
  if (!this->bond_address_.empty() &&
      parse_mac_to_bda(this->bond_address_, bond_bda)) {
    uint32_t fp = this->bond_key_fp_(bond_bda);
    if (fp != 0)
      return fp;
  }
  return this->bond_key_fp_(link_bda);
}

void SonicareCoordinator::update_peer_identity_(const esp_ble_bond_dev_t &bond) {
  // The identity a brush distributes during pairing is its public or static
  // random address. Bluedroid keeps it next to the bond, which is filed under
  // whatever address the brush used at that moment. A zero address, or one
  // that is itself a resolvable private address (top bits 01), is no stable
  // identity — fall back to the bond address then.
  const auto &pid = bond.bond_key.pid_key;
  static const uint8_t ZERO[6] = {0};
  bool usable = (bond.bond_key.key_mask & ESP_BLE_ID_KEY_MASK) &&
                memcmp(pid.static_addr, ZERO, 6) != 0 &&
                (pid.addr_type == BLE_ADDR_TYPE_PUBLIC ||
                 (pid.static_addr[0] & 0xC0) == 0xC0);
  if (!usable) {
    this->peer_identity_.clear();
    return;
  }
  char identity[18];
  snprintf(identity, sizeof(identity), "%02X:%02X:%02X:%02X:%02X:%02X",
           pid.static_addr[0], pid.static_addr[1], pid.static_addr[2],
           pid.static_addr[3], pid.static_addr[4], pid.static_addr[5]);
  if (this->peer_identity_ != identity) {
    this->peer_identity_ = identity;
    if (this->peer_identity_ != this->bond_address_)
      ESP_LOGI(this->log_tag_.c_str(), "Bond identity %s (bond address %s)",
               identity, this->bond_address_.c_str());
  }
}

void SonicareCoordinator::add_peer_identity(
    std::map<std::string, std::string> &data) const {
  if (this->peer_identity_.empty() || this->peer_identity_ == this->bond_address_)
    return;
  // Only events about this slot's brush — ble_unpair_mac replies name
  // whatever bond they removed in mac.
  auto mac = data.find("mac");
  if (mac == data.end() || mac->second != this->bond_address_)
    return;
  data.emplace("peer_identity", this->peer_identity_);
}

void SonicareCoordinator::on_loop(uint32_t now_ms) {
  // Right after boot nothing has looked the bond up yet. Do it once the
  // stack is up, so heartbeats before the brush first connects already
  // name its identity.
  if (!this->bond_identity_loaded_ && !this->bond_address_.empty() &&
      esp_bluedroid_get_status() == ESP_BLUEDROID_STATUS_ENABLED) {
    this->bond_identity_loaded_ = true;
    this->refresh_bond_status_();
  }
  // ATT watchdog: an in-flight operation whose completion event never
  // arrives (Bluedroid response loss, SMP handshake that never completes,
  // …) would otherwise hold the ATT slot forever — and since the
  // single-ATT-op scheduler defers concurrent reads/writes behind that
  // slot, the queue would wedge until disconnect. One net for all tracked
  // ops: force-clear every marker after ATT_WATCHDOG_MS without progress,
  // resolve a stuck read towards HA, and keep the queue draining.
  if (this->att_busy_() && this->att_last_progress_ms_ != 0 &&
      (now_ms - this->att_last_progress_ms_) > ATT_WATCHDOG_MS) {
    ESP_LOGW(this->log_tag_.c_str(),
             "ATT op got no response in %us (read=0x%04X probe=0x%04X "
             "write=0x%04X reg=%u cccd=%u retry=%d smp=%d) — clearing, "
             "draining %u queued call(s)",
             (unsigned) (ATT_WATCHDOG_MS / 1000), this->pending_handle_,
             this->probe_handle_, this->write_handle_,
             (unsigned) this->reg_notify_pending_,
             (unsigned) this->pending_cccd_writes_,
             (int) this->retry_read_after_auth_,
             (int) this->encryption_requested_,
             (unsigned) this->pending_calls_.size());
    // Our own plain ENCRYPT never completed: ask for MITM (a new pairing)
    // next time instead of repeating the same request, as the firmware
    // before the encryption option did.
    if (this->encryption_requested_ && !this->auth_completed_ &&
        this->last_sec_act_ == ESP_BLE_SEC_ENCRYPT && !this->repair_next_) {
      ESP_LOGW(this->log_tag_.c_str(),
               "Encryption with the stored key got no answer — pairing "
               "again on the next attempt");
      this->repair_next_ = true;
    }
    // A read is stuck either in the pending slot or parked on an SMP
    // handshake that never completed — resolve it towards HA so the
    // future doesn't run into its batch timeout.
    if (this->pending_handle_ != 0 ||
        (this->retry_read_after_auth_ && !this->pending_char_uuid_.empty())) {
      this->emit_data_(this->pending_char_uuid_, "", "read_timeout");
    }
    if (this->probe_handle_ != 0) {
      // No ready-fallback needed here (unlike the shaver): ready fires
      // unconditionally from SEARCH_CMPL, the probe only drives the
      // pair flow — and pair-mode has its own timeout.
      ESP_LOGW(this->log_tag_.c_str(), "Pairing probe never resolved");
    }
    this->pending_handle_ = 0;
    this->pending_char_uuid_.clear();
    this->pending_service_uuid_.clear();
    this->probe_handle_ = 0;
    this->write_handle_ = 0;
    this->reg_notify_pending_ = 0;
    this->pending_cccd_writes_ = 0;
    this->retry_read_after_auth_ = false;
    this->encryption_requested_ = false;
    this->pending_eager_smp_ = false;
    this->att_last_progress_ms_ = 0;
    this->run_deferred_resubscribe_();
    this->drain_pending_calls_();
  }

  // Unpair drain window — re-enable + emit `unpaired` after the BLE stack
  // had time to finish GAP_DISCONNECT and drain in-flight notifications.
  if (this->unpair_pending_ && now_ms >= this->unpair_until_ms_) {
    this->unpair_pending_ = false;
    this->unpair_until_ms_ = 0;
    this->set_enabled_(true);
    this->emit_status_("unpaired",
                       {{"previous_mac", this->unpair_previous_mac_},
                        {"identity_source", this->identity_source_}});
    ESP_LOGI(this->log_tag_.c_str(),
             "Unpair complete — back to UUID-scan mode (was: %s)",
             this->unpair_previous_mac_.empty() ? "<none>"
                                                : this->unpair_previous_mac_.c_str());
    this->unpair_previous_mac_.clear();
  }
  // Release timer
  if (this->released_ && this->release_duration_ms_ != 0 &&
      now_ms - this->released_at_ms_ >= this->release_duration_ms_)
    this->end_release("timeout");
  // Auth failure backoff recovery
  if (this->backoff_until_ms_ != 0 && now_ms >= this->backoff_until_ms_) {
    ESP_LOGI(this->log_tag_.c_str(), "Auth backoff expired — re-enabling BLE");
    this->backoff_until_ms_ = 0;
    this->auth_fail_count_ = 0;
    this->set_enabled_(true);
  }
  // Sample the scan mode for as long as a discovery window is open. Cheap
  // (a member read), and it is the only way to tell a window that opened
  // late from one that never opened at all — see scanner_ever_active_.
  if (!this->scanner_ever_active_ &&
      (this->pair_mode_active_ || this->scan_mode_active_)) {
    auto *tracker = esp32_ble_tracker::global_esp32_ble_tracker;
    if (tracker != nullptr && tracker->get_scan_active())
      this->scanner_ever_active_ = true;
  }
  // Pair-mode timeout
  if (this->pair_mode_active_ && now_ms >= this->pair_mode_until_ms_) {
    bool had_auth = this->auth_completed_;
    this->auth_fail_count_ = 0;
    this->pair_mode_active_ = false;
    this->pair_mode_until_ms_ = 0;
    this->target_mac_.clear();
    this->set_enabled_(false);
    // Defensive fallback: if SMP succeeded but the probe-read never came back
    // (brush walked away mid-flow), the bond is already in NVS via the Worker.
    // Emit pair_complete anyway so HA can finish the config flow — marked
    // post_auth_no_probe so HA knows model/ble_name aren't filled and may
    // need a follow-up ble_get_info.
    if (had_auth && !this->bond_address_.empty()) {
      ESP_LOGW(this->log_tag_.c_str(), "Pair-mode timed out after AUTH_CMPL — emitting pair_complete anyway");
      // Mode-B auto-discovery just persisted an identity → flip to "nvs".
      // YAML-pinned identities never pass through "none", so the guard is
      // a no-op for them.
      if (this->identity_source_ == IDENTITY_SOURCE_NONE) {
        this->identity_source_ = IDENTITY_SOURCE_NVS;
      }
      this->emit_status_("pair_complete", {
          {"identity_address", this->bond_address_},
          {"peer_identity", this->peer_identity_or_bond_()},
          {"identity_source", this->identity_source_},
          {"bonding", "bonded"},
          {"note", "post_auth_no_probe"},
      });
    } else {
      ESP_LOGW(this->log_tag_.c_str(), "Pair-mode timed out without successful pairing");
      if (!this->scanner_ever_active_)
        this->warn_scanner_stayed_passive_("Pair-mode");
      // Carry the scanner state so Home Assistant can tell "no brush answered"
      // apart from "we were scanning passively and could never have seen one".
      this->emit_status_("pair_timeout", {
          {"scanner_passive", this->scanner_ever_active_ ? "false" : "true"},
      });
    }
  }
  // Scan-mode timeout: report aggregate count and disable.
  if (this->scan_mode_active_ && now_ms >= this->scan_mode_until_ms_) {
    ESP_LOGI(this->log_tag_.c_str(), "Scan-mode finished (%u unique MACs)",
             (unsigned) this->scan_seen_macs_.size());
    char count_str[8];
    snprintf(count_str, sizeof(count_str), "%u",
             (unsigned) this->scan_seen_macs_.size());
    bool found_nothing = this->scan_seen_macs_.empty();
    this->scan_mode_active_ = false;
    this->scan_mode_until_ms_ = 0;
    this->scan_seen_macs_.clear();
    this->set_enabled_(false);
    // An empty result on a passive scanner says nothing about what is in
    // range — explain that rather than let it read as "no brush nearby".
    if (found_nothing && !this->scanner_ever_active_)
      this->warn_scanner_stayed_passive_("Scan-mode");
    this->emit_status_("scan_complete", {{"count", count_str}});
  }
}

void SonicareCoordinator::warn_scanner_stayed_passive_(const char *window) {
  // Home Assistant owns this setting whenever bluetooth_proxy is compiled in:
  // it pins the scanner per device and overrides the YAML scan_parameters at
  // runtime, so pointing the user at the YAML alone would be misleading.
  ESP_LOGW(this->log_tag_.c_str(),
           "%s ran its whole window with the BLE scanner PASSIVE — the "
           "toothbrush could not be discovered. Sonicare handles send their "
           "service UUID only in the scan response, which a passive scan "
           "never requests. Set this device's Bluetooth scanning mode to "
           "Active in Home Assistant (Settings > Devices & Services > ESPHome "
           "> Configure); it overrides the esp32_ble_tracker scan_parameters "
           "at runtime.",
           window);
}

void SonicareCoordinator::set_enabled_(bool enabled) {
  if (enabled && this->released_) {
    ESP_LOGD(this->log_tag_.c_str(), "Released — not re-enabling yet");
    return;
  }
  if (this->set_enabled_cb_)
    this->set_enabled_cb_(enabled);
}

void SonicareCoordinator::release(uint32_t timeout_s, bool forever) {
  if (timeout_s == 0)
    timeout_s = RELEASE_DEFAULT_S;
  if (timeout_s > RELEASE_MAX_S)
    timeout_s = RELEASE_MAX_S;
  if (this->pair_mode_active_ || this->scan_mode_active_) {
    ESP_LOGW(this->log_tag_.c_str(),
             "ble_release requested during pairing or a scan — ignored");
    return;
  }
  if (forever)
    ESP_LOGI(this->log_tag_.c_str(),
             "Released until ble_connect — the brush is free for other connections");
  else
    ESP_LOGI(this->log_tag_.c_str(),
             "Released for %us — the brush is free for other connections",
             (unsigned) timeout_s);
  // Our own disconnect: not a rapid disconnect that hints at a stale bond.
  this->connect_time_ms_ = 0;
  this->set_enabled_(false);  // disconnects if connected
  this->released_ = true;
  this->released_at_ms_ = millis();
  this->release_duration_ms_ = forever ? 0 : timeout_s * 1000;
  char timeout_str[12];
  if (forever)
    snprintf(timeout_str, sizeof(timeout_str), "-1");
  else
    snprintf(timeout_str, sizeof(timeout_str), "%u", (unsigned) timeout_s);
  this->emit_status_("released", {{"timeout_s", timeout_str}});
}

void SonicareCoordinator::fail_pair_mode_(const char *reason,
                                          const std::string &fail_reason) {
  // Same as the shaver bridge: a brush that keeps rejecting a fresh pairing
  // most likely still holds an earlier one (phone, another bridge, or this
  // bridge before an unpair). Waiting out the window would only end in a
  // misleading pair_timeout ("no brush appeared"), so stop and say why.
  this->auth_fail_count_ = 0;
  this->pair_drop_count_ = 0;
  this->pair_mode_active_ = false;
  this->pair_mode_until_ms_ = 0;
  this->target_mac_.clear();
  this->set_enabled_(false);
  this->emit_status_("pair_failed", {
      {"reason", reason},
      {"fail_reason", fail_reason},
  });
}

int32_t SonicareCoordinator::release_remaining_s() const {
  if (!this->released_)
    return 0;
  if (this->release_duration_ms_ == 0)
    return -1;
  uint32_t elapsed = millis() - this->released_at_ms_;
  if (elapsed >= this->release_duration_ms_)
    return 0;
  return (int32_t) ((this->release_duration_ms_ - elapsed + 999) / 1000);
}

void SonicareCoordinator::end_release(const char *reason) {
  if (!this->released_)
    return;
  this->released_ = false;
  this->release_duration_ms_ = 0;
  // Only a slot with a brush reconnects; an unbound slot stays idle until
  // pairing enables it. A running auth backoff or unpair drain keeps its
  // own timer: it re-enables when it is done.
  if (this->backoff_until_ms_ != 0 || this->unpair_pending_) {
    ESP_LOGI(this->log_tag_.c_str(),
             "Release ended (%s) — reconnecting after the running backoff",
             reason);
  } else if (this->identity_source_ != IDENTITY_SOURCE_NONE) {
    ESP_LOGI(this->log_tag_.c_str(), "Release ended (%s) — reconnecting",
             reason);
    this->set_enabled_(true);
  } else {
    ESP_LOGI(this->log_tag_.c_str(), "Release ended (%s)", reason);
  }
  this->emit_status_("release_ended", {{"reason", reason}});
}

void SonicareCoordinator::set_pair_mode(bool enable, uint32_t timeout_s) {
  if (this->mode_ != MODE_STANDALONE) {
    ESP_LOGW(this->log_tag_.c_str(), "ble_pair_mode requested on non-standalone bridge — ignored "
                  "(Mode A pairs via the configured ble_client MAC)");
    return;
  }
  if (enable) {
    if (this->released_)
      this->end_release("pair");
    // Failures from normal use or an earlier window must not count
    // towards pair_failed, and a running backoff must not re-enable or
    // reset the counter in the middle of the window.
    this->auth_fail_count_ = 0;
    this->pair_drop_count_ = 0;
    this->backoff_until_ms_ = 0;
    if (timeout_s == 0)
      timeout_s = 60;
    if (timeout_s > 600)
      timeout_s = 600;  // hard cap — pair-mode shouldn't linger
    this->pair_mode_active_ = true;
    this->pair_mode_until_ms_ = millis() + timeout_s * 1000;
    ESP_LOGI(this->log_tag_.c_str(), "Pair-mode enabled for %us", (unsigned) timeout_s);
    this->scanner_ever_active_ = false;
    this->set_enabled_(true);
    char timeout_str[8];
    snprintf(timeout_str, sizeof(timeout_str), "%u", (unsigned) timeout_s);
    this->emit_status_("pair_mode_started", {{"timeout_s", timeout_str}});
  } else {
    if (!this->pair_mode_active_)
      return;
    ESP_LOGI(this->log_tag_.c_str(), "Pair-mode disabled by request");
    this->auth_fail_count_ = 0;
    this->pair_mode_active_ = false;
    this->pair_mode_until_ms_ = 0;
    this->target_mac_.clear();
    this->set_enabled_(false);
    this->emit_status_("pair_mode_stopped");
  }
}

void SonicareCoordinator::set_scan_mode(uint32_t timeout_s) {
  if (this->mode_ != MODE_STANDALONE) {
    ESP_LOGW(this->log_tag_.c_str(), "ble_scan requested on non-standalone bridge — ignored");
    return;
  }
  if (this->pair_mode_active_) {
    ESP_LOGW(this->log_tag_.c_str(), "ble_scan requested while pair-mode active — ignored");
    return;
  }
  if (timeout_s == 0)
    timeout_s = 30;
  if (timeout_s > 300)
    timeout_s = 300;
  if (this->released_)
    this->end_release("scan");
  this->scan_mode_active_ = true;
  this->scan_mode_until_ms_ = millis() + timeout_s * 1000;
  this->scan_seen_macs_.clear();
  ESP_LOGI(this->log_tag_.c_str(), "Scan-mode enabled for %us (discovery-only, no connect)",
           (unsigned) timeout_s);
  this->scanner_ever_active_ = false;
  this->set_enabled_(true);
  char timeout_str[8];
  snprintf(timeout_str, sizeof(timeout_str), "%u", (unsigned) timeout_s);
  this->emit_status_("scan_started", {{"timeout_s", timeout_str}});
}

void SonicareCoordinator::emit_scan_result(const std::string &mac,
                                            const std::string &addr_type,
                                            const std::string &local_name,
                                            const std::string &mfr_data,
                                            int rssi,
                                            const std::string &service_uuid) {
  if (!this->scan_mode_active_)
    return;
  // Dedup: only the first sighting of each MAC fires an event.
  if (!this->scan_seen_macs_.insert(mac).second)
    return;
  char rssi_str[8];
  snprintf(rssi_str, sizeof(rssi_str), "%d", rssi);
  this->emit_status_("scan_result", {
      {"result_mac", mac},
      {"addr_type", addr_type},
      {"local_name", local_name},
      {"mfr_data", mfr_data},
      {"rssi", std::string(rssi_str)},
      {"service_uuid", service_uuid},
  });
}

void SonicareCoordinator::set_pair_mac(const std::string &mac,
                                        uint32_t timeout_s) {
  if (this->mode_ != MODE_STANDALONE) {
    ESP_LOGW(this->log_tag_.c_str(), "ble_pair_mac requested on non-standalone bridge — ignored");
    return;
  }
  // set_pair_mode() below ends a release, once the MAC is valid.
  // Normalize MAC: strip dashes/colons, uppercase, then re-insert colons.
  std::string normalized;
  normalized.reserve(17);
  for (char c : mac) {
    if (c == ':' || c == '-' || c == ' ')
      continue;
    if (c >= 'a' && c <= 'f')
      c = c - 'a' + 'A';
    normalized.push_back(c);
  }
  if (normalized.length() != 12) {
    ESP_LOGW(this->log_tag_.c_str(), "Invalid MAC '%s' (need 12 hex chars after stripping) — ignored",
             mac.c_str());
    this->emit_status_("pair_timeout", {{"error", "invalid_mac"}});
    return;
  }
  std::string colon_mac;
  colon_mac.reserve(17);
  for (size_t i = 0; i < 12; i += 2) {
    if (i > 0)
      colon_mac.push_back(':');
    colon_mac.push_back(normalized[i]);
    colon_mac.push_back(normalized[i + 1]);
  }
  this->target_mac_ = colon_mac;
  ESP_LOGI(this->log_tag_.c_str(), "Pair-mode (targeted) armed for %s", colon_mac.c_str());
  // Reuse pair-mode plumbing: this turns on enabled_, starts the timer, fires
  // pair_mode_started — but parse_device on the Worker will only match this
  // exact MAC because target_mac_ is set.
  this->set_pair_mode(true, timeout_s);
}

void SonicareCoordinator::unpair() {
  // Clear the release without re-enabling: the unpair drain below
  // re-enables once the stack has settled.
  if (this->released_) {
    this->released_ = false;
    this->release_duration_ms_ = 0;
    this->emit_status_("release_ended", {{"reason", "unpair"}});
  }
  this->repair_next_ = false;
  this->encrypt_repairs_ = 0;
  this->encrypt_fallback_ = false;
  std::string previous_mac = this->bond_address_;
  ESP_LOGW(this->log_tag_.c_str(),
           "Unpair requested — removing bond and clearing identity (was: %s)",
           previous_mac.empty() ? "<none>" : previous_mac.c_str());

  // Parse bond_address_ once — used for both the targeted remove and the
  // safety-net sweep. The ESP NVS bond list is GLOBAL across all BLE clients
  // on this chip (other philips_sonicare bridges, philips_shaver, etc.), so
  // every bond touch MUST filter to bonds that match THIS brush's identity.
  // An unfiltered iterate-and-remove would silently un-bond unrelated devices.
  uint8_t our_bda[6] = {0};
  bool bda_valid = false;
  if (!previous_mac.empty()) {
    if (parse_mac_to_bda(previous_mac, our_bda)) {
      bda_valid = true;
    } else {
      ESP_LOGW(this->log_tag_.c_str(),
               "Cannot parse identity '%s' to BDA — skipping bond cleanup",
               previous_mac.c_str());
    }
  }

  // Step 1+2: targeted bond removal using the persistent identity.
  // parent_->get_remote_bda() is unreliable during teardown (zero when not
  // connected, stale when disconnect already in flight); the identity is
  // correct.
  if (bda_valid) {
    esp_err_t err = esp_ble_remove_bond_device(our_bda);
    if (err == ESP_OK) {
      ESP_LOGI(this->log_tag_.c_str(), "Bond removed for %s", previous_mac.c_str());
    } else {
      ESP_LOGW(this->log_tag_.c_str(),
               "esp_ble_remove_bond_device(%s) failed: %d (%s)",
               previous_mac.c_str(), err, esp_err_to_name(err));
    }
  }

  // Step 3: safety-net sweep — ONLY entries whose BDA matches our identity.
  // Catches edge cases where bond_address_ was stored in a slightly
  // different format than what the bond list returns. Other bonds on the
  // same ESP must stay intact.
  if (bda_valid) {
    int total = esp_ble_get_bond_device_num();
    if (total > 0) {
      auto *list = (esp_ble_bond_dev_t *) malloc(sizeof(esp_ble_bond_dev_t) * total);
      if (list != nullptr) {
        esp_err_t list_err = esp_ble_get_bond_device_list(&total, list);
        if (list_err == ESP_OK) {
          for (int i = 0; i < total; i++) {
            if (memcmp(list[i].bd_addr, our_bda, 6) != 0)
              continue;  // belongs to another component — leave alone
            esp_err_t rm_err = esp_ble_remove_bond_device(list[i].bd_addr);
            if (rm_err == ESP_OK) {
              ESP_LOGI(this->log_tag_.c_str(),
                       "Bond-sweep removed lingering entry for %s",
                       previous_mac.c_str());
            } else {
              ESP_LOGW(this->log_tag_.c_str(),
                       "Bond-sweep failed for %s: %d (%s)",
                       previous_mac.c_str(), rm_err, esp_err_to_name(rm_err));
            }
          }
        }
        free(list);
      }
    }
  }

  // Worker wipes NVS-persisted identity + resets uuid_scan_mode_.
  if (this->unpair_cb_)
    this->unpair_cb_();
  this->bond_address_.clear();
  this->peer_identity_.clear();
  this->peer_is_bonded_ = false;
  // NVS-backed identity is gone → bridge is now unpaired. YAML-pinned
  // identity stays "yaml" because the YAML config will re-apply at the
  // next reboot regardless of NVS state.
  if (this->identity_source_ == IDENTITY_SOURCE_NVS) {
    this->identity_source_ = IDENTITY_SOURCE_NONE;
  }

  // Synchronously clear cached connection state so a probe between unpair and
  // the actual GAP_DISCONNECT_EVT doesn't report a half-alive bridge (stale
  // connected_ + model + name with mac=00:00).
  this->connected_ = false;
  this->services_discovered_ = false;
  this->model_number_.clear();
  this->remote_name_.clear();
  // Subscriptions are tied to the previous brush's char handles (HA registered
  // them against an entry that's now gone). After a brush swap they'd
  // resubscribe against stale UUIDs and emit a flurry of "characteristic not
  // found" warnings — clear here so the new brush starts clean.
  this->desired_subscriptions_.clear();
  // The per-link bookkeeping has to go with it. It normally dies in
  // DISCONNECT_EVT, but unpair can run while no disconnect ever reaches us
  // (the link was already down, or the client is re-targeted at a new
  // address): notify_map_ then survives into the *next* connection, where
  // subscribe() reads it as "already subscribed" and skips the CCCD write.
  // The subscription is dead from that moment on — nothing is ever notified
  // and the handshake stalls with no error anywhere.
  this->notify_map_.clear();
  this->cccd_map_.clear();
  this->char_props_map_.clear();
  // Drop any queued GATT calls — they'd race the disconnect.
  if (!this->pending_calls_.empty()) {
    ESP_LOGW(this->log_tag_.c_str(),
             "Discarding %u queued GATT call(s) on unpair",
             (unsigned) this->pending_calls_.size());
    this->pending_calls_.clear();
  }
  // Reset the ATT scheduler — in-flight markers refer to the connection
  // being torn down.
  this->pending_handle_ = 0;
  this->pending_char_uuid_.clear();
  this->pending_service_uuid_.clear();
  this->write_handle_ = 0;
  this->probe_handle_ = 0;
  this->reg_notify_pending_ = 0;
  this->pending_cccd_writes_ = 0;
  this->retry_read_after_auth_ = false;
  this->att_last_progress_ms_ = 0;

  // Step 4: force a disconnect, but defer re-enable + the unpaired event by
  // UNPAIR_DRAIN_MS so the BLE stack has time to finish GAP_DISCONNECT and
  // any in-flight notifications drain. The state machine completes in
  // on_loop(); a sync re-enable here raced the disconnect and could wedge
  // the BLE stack until reboot.
  this->set_enabled_(false);
  this->unpair_previous_mac_ = previous_mac;
  this->unpair_pending_ = true;
  this->unpair_until_ms_ = millis() + UNPAIR_DRAIN_MS;
}

void SonicareCoordinator::remove_bond_by_mac(const std::string &mac) {
  uint8_t bda[6] = {0};
  if (!parse_mac_to_bda(mac, bda)) {
    ESP_LOGW(this->log_tag_.c_str(),
             "unpair_mac: cannot parse MAC '%s' — ignoring", mac.c_str());
    // emit_status_ sets `mac` to this slot's brush, so the MAC the caller
    // asked about travels in its own field.
    this->emit_status_("bond_removal_failed",
                       {{"requested_mac", mac}, {"reason", "bad_mac"}});
    return;
  }

  ESP_LOGW(this->log_tag_.c_str(),
           "unpair_mac: removing any bond for %s (slot-independent)",
           mac.c_str());

  bool removed = false;
  // Targeted removal.
  if (esp_ble_remove_bond_device(bda) == ESP_OK) {
    removed = true;
    ESP_LOGI(this->log_tag_.c_str(), "unpair_mac: bond removed for %s",
             mac.c_str());
  }

  // Safety-net sweep — only entries whose BDA matches the requested MAC, so
  // bonds for other slots / components on this same chip stay intact.
  int total = esp_ble_get_bond_device_num();
  if (total > 0) {
    auto *list = (esp_ble_bond_dev_t *) malloc(sizeof(esp_ble_bond_dev_t) * total);
    if (list != nullptr) {
      if (esp_ble_get_bond_device_list(&total, list) == ESP_OK) {
        for (int i = 0; i < total; i++) {
          if (memcmp(list[i].bd_addr, bda, 6) != 0)
            continue;  // belongs to another device — leave alone
          if (esp_ble_remove_bond_device(list[i].bd_addr) == ESP_OK) {
            removed = true;
            ESP_LOGI(this->log_tag_.c_str(),
                     "unpair_mac: swept lingering bond for %s", mac.c_str());
          }
        }
      }
      free(list);
    }
  }

  if (!removed)
    ESP_LOGI(this->log_tag_.c_str(),
             "unpair_mac: no stored bond found for %s", mac.c_str());
  // Distinct status from the slot-unpair `unpaired` event so the config
  // flow's slot-unpair listener never mistakes this manual call for its own.
  this->emit_status_(removed ? "bond_removed" : "bond_not_found",
                     {{"requested_mac", mac}});
}

std::string SonicareCoordinator::get_device_mac() {
  if (this->parent_ == nullptr)
    return "00:00:00:00:00:00";
  char mac[18];
  auto *bda = this->parent_->get_remote_bda();
  snprintf(mac, sizeof(mac), "%02X:%02X:%02X:%02X:%02X:%02X",
           bda[0], bda[1], bda[2], bda[3], bda[4], bda[5]);
  return std::string(mac);
}

void SonicareCoordinator::on_gattc_event(esp_gattc_cb_event_t event,
                                           esp_gatt_if_t gattc_if,
                                           esp_ble_gattc_cb_param_t *param) {
  // parent_ is guaranteed non-null by the ESPHome setup ordering, but events
  // can in theory be queued during early init — bail out defensively.
  if (this->parent_ == nullptr)
    return;
  switch (event) {
    case ESP_GATTC_CONNECT_EVT: {
      if (memcmp(param->connect.remote_bda,
                 this->parent_->get_remote_bda(), 6) != 0)
        break;
      // Initial link parameters (central's defaults). Sizes the fast-interval
      // window the post-connect read batch races against — the peripheral
      // may request power-save parameters later (invisible as an event:
      // ESPHome drops ESP_GAP_BLE_UPDATE_CONN_PARAMS_EVT, hence the poll in
      // log_conn_params_if_changed_).
      ESP_LOGI(this->log_tag_.c_str(),
               "Conn params initial: interval=%u ms latency=%u timeout=%u ms",
               (unsigned) (param->connect.conn_params.interval * 125 / 100),
               (unsigned) param->connect.conn_params.latency,
               (unsigned) (param->connect.conn_params.timeout * 10));
      this->last_conn_interval_units_ = param->connect.conn_params.interval;
      break;
    }

    case ESP_GATTC_OPEN_EVT: {
      // A brush-initiated handshake on this link is not ours: only a failed
      // plain ENCRYPT this bridge requested switches to MITM. Reset
      // here, not on disconnect: the failed AUTH_CMPL of a dropped link
      // can arrive after its DISCONNECT and still needs the old value.
      this->last_sec_act_ = ESP_BLE_SEC_ENCRYPT_MITM;
      if (param->open.status == ESP_GATT_OK && this->released_) {
        // A connect that was already under way when ble_release came in.
        ESP_LOGI(this->log_tag_.c_str(),
                 "Connected while released — disconnecting again");
        // Our own disconnect: not a rapid disconnect that hints at a
        // stale bond.
        this->connect_time_ms_ = 0;
        this->set_enabled_(false);
        // The standalone client was disabled while still connecting, so
        // set_enabled(false) had no connection to close and returns early
        // now. Close this link directly.
        esp_ble_gattc_close(gattc_if, param->open.conn_id);
        break;
      }
      if (param->open.status == ESP_GATT_OK) {
        this->auth_completed_ = false;
        this->connect_time_ms_ = millis();
        // A fresh link carries no live notify registrations, whatever the
        // previous one left behind — the CCCD has to be written again for
        // this connection. Clearing here makes that an invariant instead of
        // relying on every teardown path having run. desired_subscriptions_
        // is deliberately untouched: that is the wish list resubscribe_all_
        // rebuilds from in SEARCH_CMPL.
        this->notify_map_.clear();
        this->cccd_map_.clear();
        this->char_props_map_.clear();
        this->resubscribe_after_auth_ = false;
        this->refresh_bond_status_();
        this->bond_key_fp_at_connect_ =
            this->bond_key_fp_for_link_(param->open.remote_bda);
        ESP_LOGI(this->log_tag_.c_str(), "Connected to Sonicare (%s)",
                 this->get_device_mac().c_str());
        this->connected_ = true;
        if (this->bridge_)
          this->bridge_->publish_connected(true);
        this->emit_status_("connected");
      } else {
        ESP_LOGW(this->log_tag_.c_str(), "Connection failed, status=%d", param->open.status);
      }
      break;
    }

    case ESP_GATTC_DISCONNECT_EVT: {
      // Pair-mode: a brush that drops every link right after our pairing
      // request never gets as far as a failed AUTH_CMPL (seen on a
      // Prestige that still held an earlier pairing with this bridge).
      // Give up after a few such links instead of hammering it until the
      // window ends.
      if (this->pair_mode_active_ && this->encryption_requested_ &&
          !this->auth_completed_ && this->connect_time_ms_ != 0 &&
          (millis() - this->connect_time_ms_) <= RAPID_DISCONNECT_THRESHOLD_MS) {
        this->pair_drop_count_++;
        ESP_LOGW(this->log_tag_.c_str(),
                 "Pair-mode: link dropped during pairing (%d/%d)",
                 this->pair_drop_count_, MAX_PAIR_DROPS);
        if (this->pair_drop_count_ >= MAX_PAIR_DROPS) {
          ESP_LOGE(this->log_tag_.c_str(),
                   "Pair-mode: the brush keeps dropping the link during "
                   "pairing — disarming, emitting pair_failed (brush likely "
                   "holds another pairing)");
          char reason_str[8];
          snprintf(reason_str, sizeof(reason_str), "0x%02X",
                   param->disconnect.reason);
          this->fail_pair_mode_("rapid_disconnects", reason_str);
        }
      }
      // Stale bond detection: if auth never completed and disconnect
      // was rapid, the bond keys may be out of sync.
      if (this->auth_completed_ ||
          this->connect_time_ms_ == 0 ||
          (millis() - this->connect_time_ms_) > RAPID_DISCONNECT_THRESHOLD_MS) {
        this->rapid_disconnect_count_ = 0;
      } else {
        this->rapid_disconnect_count_++;
        ESP_LOGW(this->log_tag_.c_str(), "Rapid disconnect without auth (%d/%d)",
                 this->rapid_disconnect_count_, MAX_RAPID_DISCONNECTS);
        if (this->rapid_disconnect_count_ >= MAX_RAPID_DISCONNECTS) {
          ESP_LOGW(this->log_tag_.c_str(), "Removing stale bond for %s", this->get_device_mac().c_str());
          esp_ble_remove_bond_device(this->parent_->get_remote_bda());
          this->rapid_disconnect_count_ = 0;
        }
      }
      ESP_LOGW(this->log_tag_.c_str(), "Disconnected from Sonicare (reason=0x%02X). "
               "%d subscription(s) will be restored on reconnect.",
               param->disconnect.reason,
               this->desired_subscriptions_.size());
      this->connected_ = false;
      this->services_discovered_ = false;
      if (this->bridge_)
        this->bridge_->publish_connected(false);
      this->pending_handle_ = 0;
      this->pending_char_uuid_.clear();
      this->pending_service_uuid_.clear();
      this->retry_read_after_auth_ = false;
      this->encryption_requested_ = false;
      this->pending_eager_smp_ = false;
      this->resubscribe_after_auth_ = false;
      this->write_handle_ = 0;
      this->reg_notify_pending_ = 0;
      this->pending_cccd_writes_ = 0;
      this->att_last_progress_ms_ = 0;
      this->name_handle_ = 0;
      this->notify_map_.clear();
      this->cccd_map_.clear();
      this->char_props_map_.clear();
      this->condor_tx_ack_handle_ = 0;
      this->condor_rx_handle_ = 0;
      this->condor_wire_tx_seq_ = 1;
      this->condor_tx_reasm_.clear();
      this->condor_resp_drop_logged_ = false;
      this->last_notify_ms_.clear();
      this->pending_calls_.clear();
      char reason_str[5];
      snprintf(reason_str, sizeof(reason_str), "0x%02X", param->disconnect.reason);
      this->emit_status_("disconnected", {{"reason", reason_str}});
      if (this->on_disconnect_cb_) {
        const std::string &bid = this->bridge_ ? this->bridge_->get_bridge_id()
                                                : std::string();
        this->on_disconnect_cb_(this->get_device_mac(), bid);
      }
      break;
    }

    case ESP_GATTC_SEARCH_CMPL_EVT: {
      ESP_LOGI(this->log_tag_.c_str(), "Service discovery complete");
      this->services_discovered_ = true;
      this->encryption_requested_ = false;
      // A bonded peer gets its link encrypted right after MTU (the eager
      // SMP below). Until then every CCCD write bounces with
      // INSUF_ENCRYPTION, and Bluedroid does not send them again once the
      // link is encrypted. So the subscriptions wait for AUTH_CMPL —
      // unless the link is already encrypted (the stack or the brush got
      // there first) or the slot encrypts only on demand.
      bool encrypt_first = this->peer_is_bonded_ && !this->auth_completed_ &&
                           this->encryption_mode_ != ENCRYPTION_ON_DEMAND;
      if (!this->desired_subscriptions_.empty()) {
        if (encrypt_first) {
          ESP_LOGI(this->log_tag_.c_str(),
                   "Restoring %d notification subscription(s) once the link is encrypted",
                   this->desired_subscriptions_.size());
          this->resubscribe_after_auth_ = true;
        } else {
          ESP_LOGI(this->log_tag_.c_str(), "Restoring %d notification subscription(s)...",
                   this->desired_subscriptions_.size());
          this->resubscribe_all_();
        }
      }
      // Read GAP Device Name (0x2A00) for display in HA config flow
      if (this->remote_name_.empty()) {
        auto gap_svc = espbt::ESPBTUUID::from_uint16(0x1800);
        auto name_chr = espbt::ESPBTUUID::from_uint16(0x2A00);
        auto *chr = this->parent_->get_characteristic(gap_svc, name_chr);
        if (chr) {
          this->name_handle_ = chr->handle;
          auto status = esp_ble_gattc_read_char(
              this->parent_->get_gattc_if(),
              this->parent_->get_conn_id(),
              chr->handle, ESP_GATT_AUTH_REQ_NONE);
          if (status != ESP_GATT_OK) {
            ESP_LOGD(this->log_tag_.c_str(), "Failed to initiate device name read: %d", status);
            this->name_handle_ = 0;
          }
        }
      }
      // Read Model Number (Device Info 0x180A → 0x2A24) — used in
      // SonicareBridge selection UI in the HA config flow so the user can
      // tell which physical brush is on which bridge.
      if (this->model_number_.empty()) {
        auto info_svc = espbt::ESPBTUUID::from_uint16(0x180A);
        auto model_chr = espbt::ESPBTUUID::from_uint16(0x2A24);
        auto *chr = this->parent_->get_characteristic(info_svc, model_chr);
        if (chr) {
          this->model_handle_ = chr->handle;
          auto status = esp_ble_gattc_read_char(
              this->parent_->get_gattc_if(),
              this->parent_->get_conn_id(),
              chr->handle, ESP_GATT_AUTH_REQ_NONE);
          if (status != ESP_GATT_OK) {
            ESP_LOGD(this->log_tag_.c_str(), "Failed to initiate model number read: %d", status);
            this->model_handle_ = 0;
          }
        }
      }
      // Pairing probe.
      //
      // Classic (Sonicare service 477ea600-…) bonded peer: skip the probe
      // read entirely and encrypt right after MTU. Without eager
      // encryption, HA's post-ready initial-poll reads race the SMP
      // handshake and get dropped (only one of them gets retried via
      // retry_read_after_auth_). The security action follows the slot's
      // `encryption:` option (bonded_sec_act_()); `on_demand` skips this
      // and takes the probe path below.
      //
      // Classic open-GATT peer (HX6340 Kids etc.) OR not-yet-bonded peer:
      // still do the probe read. A success means open-GATT (no encryption
      // needed); INSUF_AUTH triggers the existing pairing flow.
      //
      // Condor (newer protocol, e50ba3c0-…): no equivalent read-probe
      // char exists on V4 (HX742X) — Protocol Config (e50b0005) is
      // absent there, and the other Condor chars are notify-/write-only.
      // All known Condor brushes require bonding (HX742X confirmed by
      // multiple users), so we trigger SMP directly via
      // esp_ble_set_encryption() once we see the Condor service in the
      // discovered tree. If a future Condor brush turns out to be open-
      // GATT, the SMP request will fail and we'll need a per-model
      // fallback.
      {
        auto sonicare_svc = espbt::ESPBTUUID::from_raw(
            "477ea600-a260-11e4-ae37-0002a5d50001");
        auto handle_state = espbt::ESPBTUUID::from_raw(
            "477ea600-a260-11e4-ae37-0002a5d54010");
        auto *chr = this->parent_->get_characteristic(sonicare_svc, handle_state);
        if (chr && this->peer_is_bonded_ && !this->encryption_requested_ &&
            this->encryption_mode_ != ENCRYPTION_ON_DEMAND) {
          // Defer eager SMP until after MTU negotiation completes.
          // HX960V races with concurrent MTU negotiation: SMP request fired
          // immediately after SEARCH_CMPL is lost on the brush side (no
          // response → supervision timeout at ~6 s → disconnect loop).
          // HX9992 is robust to the race but HX960V is not, so we wait for
          // ESP_GATTC_CFG_MTU_EVT before kicking off SMP.
          ESP_LOGD(this->log_tag_.c_str(),
                   "Bonded Classic peer — eager SMP queued for post-MTU");
          this->pending_eager_smp_ = true;
          // Arms the ATT gate (att_busy_) so queued reads don't fire onto
          // the not-yet-encrypted link between here and CFG_MTU_EVT.
          this->att_progress_();
        } else if (chr) {
          this->probe_handle_ = chr->handle;
          auto probe_status = esp_ble_gattc_read_char(
              this->parent_->get_gattc_if(),
              this->parent_->get_conn_id(),
              chr->handle, ESP_GATT_AUTH_REQ_NONE);
          if (probe_status != ESP_GATT_OK) {
            // Don't leave the ATT gate armed on a probe that never went
            // out — queued reads would wedge until the watchdog.
            ESP_LOGW(this->log_tag_.c_str(),
                     "Probe read request failed, status=%d", probe_status);
            this->probe_handle_ = 0;
          } else {
            this->att_progress_();
          }
        } else {
          auto condor_svc = espbt::ESPBTUUID::from_raw(
              "e50ba3c0-af04-4564-92ad-fef019489de6");
          bool condor = this->parent_->get_service(condor_svc) != nullptr;
          if (condor && this->pair_mode_active_ && !this->auth_completed_) {
            ESP_LOGI(this->log_tag_.c_str(),
                     "Condor service detected — initiating SMP encryption");
            this->request_encryption_(ESP_BLE_SEC_ENCRYPT);
          } else if (condor && encrypt_first) {
            // Bonded Condor peer: encrypt after MTU like a bonded Classic
            // peer. Before, nothing asked — the link was only encrypted
            // because the failing CCCD writes made the stack raise security.
            ESP_LOGD(this->log_tag_.c_str(),
                     "Bonded Condor peer — eager SMP queued for post-MTU");
            this->pending_eager_smp_ = true;
            this->att_progress_();
          }
        }
      }
      // Nothing is going to encrypt this link after all (neither service
      // known): don't let the subscriptions wait for an AUTH_CMPL that
      // never comes.
      if (!this->pending_eager_smp_ && !this->encryption_requested_)
        this->run_deferred_resubscribe_();
      this->emit_status_("ready", {{"version", PHILIPS_SONICARE_VERSION}});
      if (this->on_ready_cb_) {
        const std::string &bid = this->bridge_ ? this->bridge_->get_bridge_id()
                                                : std::string();
        this->on_ready_cb_(this->get_device_mac(), bid);
      }

      // Drain any HA service calls that arrived before service discovery
      // completed (HA's coordinator fires read/subscribe/unsubscribe on
      // 'connected', not waiting for 'ready'). The drain loop stops as
      // soon as one call occupies the ATT slot — in particular, the
      // resubscribe burst started above has already armed the gate, so
      // queued reads stay deferred until every CCCD write is confirmed
      // instead of racing the burst.
      if (!this->pending_calls_.empty()) {
        ESP_LOGI(this->log_tag_.c_str(), "Draining %u queued call(s) deferred until discovery",
                 (unsigned) this->pending_calls_.size());
        this->drain_pending_calls_();
      }
      break;
    }

    case ESP_GATTC_CFG_MTU_EVT: {
      // MTU negotiation just completed. If SEARCH_CMPL deferred an eager
      // SMP because peer_is_bonded_, fire it now — running SMP before MTU
      // settles loses the pairing request on the brush side for some
      // models (HX960V observed; HX9992 robust).
      if (this->pending_eager_smp_) {
        this->pending_eager_smp_ = false;
        esp_ble_sec_act_t sec_act = this->bonded_sec_act_();
        if (this->auth_completed_ && sec_act == ESP_BLE_SEC_ENCRYPT) {
          // The brush or the stack already encrypted the link. A plain
          // ENCRYPT on an encrypted link gets no AUTH_CMPL, so the ATT gate
          // would stay closed until the 10 s watchdog. encrypt_mitm still
          // asks, because there the request is meant to pair again.
          ESP_LOGI(this->log_tag_.c_str(),
                   "MTU negotiated — link already encrypted, skipping eager "
                   "SMP encryption");
          // pending_eager_smp_ held the ATT gate since SEARCH_CMPL, so the
          // calls queued until discovery are still waiting: release them.
          // (With a request, AUTH_CMPL does this.)
          this->run_deferred_resubscribe_();
          this->drain_pending_calls_();
        } else {
          ESP_LOGI(this->log_tag_.c_str(),
                   "MTU negotiated — triggering deferred eager SMP encryption");
          this->request_encryption_(sec_act);
        }
      }
      break;
    }

    case ESP_GATTC_READ_CHAR_EVT: {
      // Handle device name read (GAP 0x2A00) — just for display
      if (this->name_handle_ != 0 && param->read.handle == this->name_handle_) {
        if (param->read.status == ESP_GATT_OK && param->read.value_len > 0) {
          this->remote_name_ = std::string(
              reinterpret_cast<const char *>(param->read.value),
              param->read.value_len);
          ESP_LOGI(this->log_tag_.c_str(), "Device name: %s", this->remote_name_.c_str());
        } else {
          ESP_LOGD(this->log_tag_.c_str(), "Device name read failed, status=%d", param->read.status);
        }
        this->name_handle_ = 0;
        break;
      }

      // Handle model number read (Device Info 0x2A24)
      if (this->model_handle_ != 0 && param->read.handle == this->model_handle_) {
        if (param->read.status == ESP_GATT_OK && param->read.value_len > 0) {
          std::string raw(reinterpret_cast<const char *>(param->read.value),
                           param->read.value_len);
          // Trim trailing spaces / nulls — Philips pads to fixed width
          while (!raw.empty() && (raw.back() == ' ' || raw.back() == '\0'))
            raw.pop_back();
          this->model_number_ = raw;
          ESP_LOGI(this->log_tag_.c_str(), "Model number: %s", this->model_number_.c_str());
        } else {
          ESP_LOGD(this->log_tag_.c_str(), "Model number read failed, status=%d", param->read.status);
        }
        this->model_handle_ = 0;
        break;
      }

      // Pairing probe: Handle State (0x4010) from Sonicare service
      if (this->probe_handle_ != 0 && param->read.handle == this->probe_handle_) {
        if (param->read.status == ESP_GATT_OK) {
          const char *state_names[] = {"Off", "Standby", "Running", "Charging", "Shutdown"};
          uint8_t state = (param->read.value_len > 0) ? param->read.value[0] : 0xFF;
          const char *state_name = (state <= 4) ? state_names[state] : "Unknown";
          ESP_LOGI(this->log_tag_.c_str(), "Pairing probe: %s — handle state: %s (%d)",
                   this->auth_completed_ ? "bonded, encrypted reads succeed"
                                         : "open GATT (no pairing required)",
                   state_name, state);
          // Probe success is the unified pair_complete trigger. By the time
          // the probe response arrives, GAP-Name and DeviceInfo-Model reads
          // have already returned (they're issued earlier in the SEARCH_CMPL
          // handler and responses are sequential), so model + ble_name are
          // populated. auth_completed_ tells us whether the bond went through
          // SMP (bonded brushes) or skipped it (open-GATT brushes).
          if (this->pair_mode_active_) {
            char identity_str[18];
            auto *bda = this->parent_->get_remote_bda();
            snprintf(identity_str, sizeof(identity_str),
                     "%02X:%02X:%02X:%02X:%02X:%02X",
                     bda[0], bda[1], bda[2], bda[3], bda[4], bda[5]);
            this->bond_address_ = identity_str;
            this->pair_mode_active_ = false;
            this->pair_mode_until_ms_ = 0;
            this->target_mac_.clear();
            bool is_bonded = this->auth_completed_;
            // Bonded brushes: Worker already saved NVS in gap_event_handler
            // when AUTH_CMPL.success arrived. Open-GATT: there's no AUTH_CMPL,
            // call the save-identity callback explicitly.
            if (!is_bonded && this->save_identity_cb_)
              this->save_identity_cb_();
            // Mode-B auto-discovery just persisted an identity → flip the
            // source from "none" to "nvs". Mode A and Mode-B-with-YAML-MAC
            // stay "yaml" — they never pass through "none".
            if (this->identity_source_ == IDENTITY_SOURCE_NONE) {
              this->identity_source_ = IDENTITY_SOURCE_NVS;
            }
            // Open-GATT brushes have no bond and keep their bond-address
            // fallback; a bonded one gets the identity from its bond.
            this->refresh_bond_status_();
            std::map<std::string, std::string> extra = {
                {"identity_address", this->bond_address_},
                {"peer_identity", this->peer_identity_or_bond_()},
                {"identity_source", this->identity_source_},
                {"bonding", is_bonded ? "bonded" : "open_gatt"},
            };
            if (!this->model_number_.empty())
              extra["model"] = this->model_number_;
            if (!this->remote_name_.empty())
              extra["ble_name"] = this->remote_name_;
            this->emit_status_("pair_complete", extra);
          }
        } else if (param->read.status == ESP_GATT_INSUF_AUTHENTICATION ||
                   param->read.status == ESP_GATT_INSUF_ENCRYPTION) {
          ESP_LOGW(this->log_tag_.c_str(), "Pairing probe: device requires BLE bonding (status=%d) — initiating pairing",
                   param->read.status);
          this->request_encryption_(this->peer_is_bonded_
                                        ? this->bonded_sec_act_()
                                        : ESP_BLE_SEC_ENCRYPT_MITM);
        } else {
          ESP_LOGD(this->log_tag_.c_str(), "Pairing probe failed, status=%d", param->read.status);
        }
        this->probe_handle_ = 0;
        this->att_progress_();
        this->drain_pending_calls_();
        break;
      }

      // Stray-event guard: only events for the read we actually issued
      // may resolve the slot. After a watchdog force-clear, a late event
      // for the OLD read can arrive while a NEW read owns the slot —
      // without this check it would be misattributed (spurious
      // read_failed for the new uuid, and the new read's real response
      // dropped).
      if (this->pending_handle_ == 0 ||
          param->read.handle != this->pending_handle_) {
        ESP_LOGD(this->log_tag_.c_str(),
                 "Ignoring stray READ_CHAR_EVT (handle 0x%04X, status=%d, "
                 "pending 0x%04X)",
                 param->read.handle, param->read.status,
                 this->pending_handle_);
        break;
      }

      if (param->read.status != ESP_GATT_OK) {
        // Insufficient Authentication / Encryption: re-key the link, then
        // retry. Two sub-paths:
        //   - No encryption requested yet → start it and use the
        //     ``retry_read_after_auth_`` slot to retry the original read on
        //     AUTH_CMPL.
        //   - Encryption already in flight (parallel reads racing the SMP
        //     handshake — common when eager encryption was kicked off in
        //     SEARCH_CMPL): hand the read back to read_characteristic, which
        //     re-queues it via the pending_handle_ gate so AUTH_CMPL can
        //     drain it. Each read must be rescued individually because
        //     retry_read_after_auth_ only tracks a single in-flight read.
        if (param->read.status == ESP_GATT_INSUF_AUTHENTICATION ||
            param->read.status == ESP_GATT_INSUF_ENCRYPTION) {
          if (!this->encryption_requested_) {
            ESP_LOGI(this->log_tag_.c_str(),
                     "Read requires authentication (status=%d) — initiating "
                     "encryption, will retry on AUTH_CMPL",
                     param->read.status);
            // retry_read_after_auth_ keeps att_busy_ armed, so queued
            // reads stay parked until the handshake resolves instead of
            // bouncing off the half-encrypted link one by one.
            this->retry_read_after_auth_ = true;
            this->request_encryption_(this->peer_is_bonded_
                                          ? this->bonded_sec_act_()
                                          : ESP_BLE_SEC_ENCRYPT_MITM);
          } else {
            ESP_LOGD(this->log_tag_.c_str(),
                     "Read of %s raced SMP — requeuing for AUTH_CMPL",
                     this->pending_char_uuid_.c_str());
            // read_characteristic auto-queues while pending_handle_ != 0,
            // so call it before clearing the handle. It also handles the
            // MAX_PENDING_CALLS overflow and queue_full emit for us.
            this->read_characteristic(this->pending_service_uuid_,
                                      this->pending_char_uuid_);
          }
          this->pending_handle_ = 0;
          this->att_progress_();
          break;
        }
        ESP_LOGW(this->log_tag_.c_str(), "Read failed for %s, status=%d",
                 this->pending_char_uuid_.c_str(), param->read.status);
        this->emit_data_(this->pending_char_uuid_, "", "read_failed");
        this->pending_handle_ = 0;
        this->att_progress_();
        this->drain_pending_calls_();
        break;
      }

      {
        std::string hex_payload =
            format_hex(param->read.value, param->read.value_len);

        ESP_LOGI(this->log_tag_.c_str(), "Read %s: %s (%d bytes)",
                 this->pending_char_uuid_.c_str(),
                 hex_payload.c_str(), param->read.value_len);
        this->log_conn_params_if_changed_();

        this->emit_data_(this->pending_char_uuid_, hex_payload);

        this->pending_handle_ = 0;
        this->att_progress_();
        this->drain_pending_calls_();
      }
      break;
    }

    case ESP_GATTC_WRITE_CHAR_EVT: {
      if (param->write.status == ESP_GATT_OK) {
        ESP_LOGI(this->log_tag_.c_str(), "Write confirmed for handle 0x%04X", param->write.handle);
      } else {
        ESP_LOGW(this->log_tag_.c_str(), "Write FAILED for handle 0x%04X, status=%d",
                 param->write.handle, param->write.status);
      }
      // Only the HA-driven write we actually issued may free the slot —
      // Condor auto-TX_ACK writes (fired ungated from NOTIFY_EVT) land
      // here too and must not be misattributed.
      if (this->write_handle_ != 0 &&
          param->write.handle == this->write_handle_) {
        this->write_handle_ = 0;
        this->att_progress_();
        this->drain_pending_calls_();
      }
      break;
    }

    case ESP_GATTC_REG_FOR_NOTIFY_EVT: {
      // One registration of the subscribe burst resolved (the counter was
      // incremented synchronously when register_for_notify was issued, so
      // reads stay deferred across the whole burst including the CCCD
      // writes that follow below).
      if (this->reg_notify_pending_ > 0)
        this->reg_notify_pending_--;
      this->att_progress_();
      if (param->reg_for_notify.status == ESP_GATT_OK) {
        ESP_LOGI(this->log_tag_.c_str(), "Notify registered for handle 0x%04X",
                 param->reg_for_notify.handle);

        auto it = this->cccd_map_.find(param->reg_for_notify.handle);
        if (it != this->cccd_map_.end()) {
          uint16_t cccd_val = this->cccd_value_for_(param->reg_for_notify.handle);
          auto wr_status = esp_ble_gattc_write_char_descr(
              gattc_if,
              this->parent_->get_conn_id(),
              it->second,
              sizeof(cccd_val),
              (uint8_t *) &cccd_val,
              ESP_GATT_WRITE_TYPE_RSP,
              ESP_GATT_AUTH_REQ_NONE);
          if (wr_status == ESP_OK) {
            this->pending_cccd_writes_++;
            this->att_progress_();
          }
          // Issued, not accepted — the result arrives in WRITE_DESCR_EVT.
          ESP_LOGI(this->log_tag_.c_str(), "CCCD write sent for handle 0x%04X (descr 0x%04X, value 0x%04X)",
                   param->reg_for_notify.handle, it->second, cccd_val);
        }
      } else {
        ESP_LOGW(this->log_tag_.c_str(), "Notify registration failed, status=%d",
                 param->reg_for_notify.status);
      }
      // Burst may be over (last registration failed / carried no CCCD) —
      // let deferred reads resume; no-op while anything is still busy.
      this->drain_pending_calls_();
      break;
    }

    case ESP_GATTC_WRITE_DESCR_EVT: {
      // The CCCD write came back. Its status used to be dropped here, which
      // made a refused subscription indistinguishable from a live one: the
      // handle stayed in the books, nothing was ever notified, and every
      // later attempt was skipped as "already subscribed".
      //
      // The maps are keyed by characteristic handle, the event carries the
      // descriptor handle — walk cccd_map_ back.
      uint16_t char_handle = 0;
      for (const auto &entry : this->cccd_map_) {
        if (entry.second == param->write.handle) {
          char_handle = entry.first;
          break;
        }
      }

      if (param->write.status == ESP_GATT_OK) {
        // INFO, not DEBUG: this is the line that separates a live
        // subscription from a silently refused one, and a bridge logging at
        // INFO is exactly where that question comes up.
        ESP_LOGI(this->log_tag_.c_str(),
                 "CCCD write confirmed for handle 0x%04X (descr 0x%04X)",
                 char_handle, param->write.handle);
      } else {
        // Not final. Bluedroid answers an INSUF_ENCRYPTION on a descriptor
        // write by raising link security from the stored bond and sending
        // the write again on its own — one issued write can therefore
        // produce two result events, a failure followed by a confirmation
        // (measured on HX742X: FAILED at .026, confirmed at .162, with the
        // SMP handshake completing at .139 in between).
        //
        // So this branch only reports. An earlier version dropped the
        // characteristic from the bookkeeping here, which destroyed the very
        // subscription the stack was about to complete: the late
        // confirmation found no handle any more and every notification was
        // discarded. Whatever the handling of a permanently refused
        // subscription turns out to be, it cannot key off this event alone.
        ESP_LOGW(this->log_tag_.c_str(),
                 "CCCD write FAILED for handle 0x%04X (descr 0x%04X), status=%d",
                 char_handle, param->write.handle, param->write.status);
      }

      if (this->pending_cccd_writes_ > 0) {
        this->pending_cccd_writes_--;
        this->att_progress_();
        this->drain_pending_calls_();
      }
      break;
    }

    case ESP_GATTC_NOTIFY_EVT: {
      auto it = this->notify_map_.find(param->notify.handle);
      if (it == this->notify_map_.end())
        break;

      // Throttle bypass for Condor (e50b…) chars. The framed V4 protocol
      // is fundamentally incompatible with per-handle rate-limiting:
      //   • SERVER_CFG (e50b0006) delivers two handshake responses on the
      //     same handle within ~100 ms (v-negotiation + channel-config).
      //   • TX (e50b0003) carries fragmented frames — a single JSON port
      //     update can span several notifications arriving back-to-back.
      //   • RX_ACK (e50b0002) is the per-frame flow-control ack from the
      //     device; dropping any of these stalls the send window.
      // Throttling any of them silently drops handshake responses or
      // breaks frame reassembly. The throttle's value (dampening chatty
      // Classic CCCD streams) doesn't apply here — Condor already has
      // protocol-level coalescing through ChangeIndication deltas.
      const std::string &char_uuid = it->second;
      bool bypass_throttle =
          char_uuid == "e50b0006-af04-4564-92ad-fef019489de6" ||
          char_uuid == "e50b0003-af04-4564-92ad-fef019489de6" ||
          char_uuid == "e50b0002-af04-4564-92ad-fef019489de6";

      if (!bypass_throttle) {
        // Throttle: max 1 event per notify_throttle_ms_ per characteristic
        uint32_t now = millis();
        auto last_it = this->last_notify_ms_.find(param->notify.handle);
        if (last_it != this->last_notify_ms_.end() &&
            (now - last_it->second) < this->notify_throttle_ms_) {
          break;
        }
        this->last_notify_ms_[param->notify.handle] = now;
      }
      this->log_conn_params_if_changed_();

      // Condor auto-TX_ACK (fast path) — fires *before* the ESPHome-API emit
      // so the ack hits the wire on the local BLE thread (~10 ms) instead of
      // the Wi-Fi + HA round-trip (30-300 ms, occasionally above the brush's
      // ~250 ms patience window → reason=0x13 mid-brushing disconnect, see
      // GitHub issue #13). HA-side _send_tx_ack is suppressed when
      // bridge_version >= 1.6.0; both running in parallel yields a harmless
      // duplicate 1-byte write.
      if (char_uuid == "e50b0003-af04-4564-92ad-fef019489de6" &&
          param->notify.value_len >= 1) {
        if (this->condor_tx_ack_handle_ == 0) {
          auto svc = espbt::ESPBTUUID::from_raw(
              "e50ba3c0-af04-4564-92ad-fef019489de6");
          auto chr_uuid = espbt::ESPBTUUID::from_raw(
              "e50b0004-af04-4564-92ad-fef019489de6");
          auto *chr = this->parent_->get_characteristic(svc, chr_uuid);
          if (chr != nullptr) {
            this->condor_tx_ack_handle_ = chr->handle;
            ESP_LOGI(this->log_tag_.c_str(),
                     "Condor auto-TX_ACK enabled (handle 0x%04X)",
                     this->condor_tx_ack_handle_);
          }
        }
        if (this->condor_tx_ack_handle_ != 0) {
          uint8_t ack_byte = param->notify.value[0] & 0x3F;
          esp_gatt_auth_req_t auth_req = this->peer_is_bonded_
              ? ESP_GATT_AUTH_REQ_NO_MITM
              : ESP_GATT_AUTH_REQ_NONE;
          auto status = esp_ble_gattc_write_char(
              gattc_if,
              this->parent_->get_conn_id(),
              this->condor_tx_ack_handle_,
              1, &ack_byte,
              ESP_GATT_WRITE_TYPE_NO_RSP,
              auth_req);
          if (status != ESP_OK) {
            ESP_LOGW(this->log_tag_.c_str(),
                     "Auto-TX_ACK write failed: seq=0x%02X status=%d",
                     ack_byte, status);
          }
        }

        // Condor Phase B (fast path) — reassemble the framed e50b0003 stream
        // and answer each complete CHANGE_INDICATION with a CHANGE_IND_RESP
        // on the local BLE thread. HA also sends one but the bridge drops it
        // in write_characteristic, so exactly one reaches the brush, always
        // inside the ~250 ms window.
        this->condor_answer_change_indications_(param->notify.value,
                                                param->notify.value_len);
      }

      std::string hex_payload =
          format_hex(param->notify.value, param->notify.value_len);

      ESP_LOGD(this->log_tag_.c_str(), "%s %s: %s (%d bytes)",
               param->notify.is_notify ? "Notify" : "Indicate",
               it->second.c_str(),
               hex_payload.c_str(), param->notify.value_len);

      this->emit_data_(it->second, hex_payload);
      break;
    }

    default:
      break;
  }
}

void SonicareCoordinator::on_gap_event(esp_gap_ble_cb_event_t event,
                                         esp_ble_gap_cb_param_t *param) {
  if (this->parent_ == nullptr)
    return;
  switch (event) {
    case ESP_GAP_BLE_UPDATE_CONN_PARAMS_EVT: {
      // Dead in practice — ESPHome's esp32_ble swallows this event before
      // component GAP handlers run — but kept for parity with the shaver
      // bridge in case ESPHome ever forwards it.
      if (memcmp(param->update_conn_params.bda,
                 this->parent_->get_remote_bda(), 6) != 0)
        break;
      ESP_LOGI(this->log_tag_.c_str(),
               "Conn params updated: interval=%u ms latency=%u timeout=%u ms "
               "(status=%d)",
               (unsigned) (param->update_conn_params.conn_int * 125 / 100),
               (unsigned) param->update_conn_params.latency,
               (unsigned) (param->update_conn_params.timeout * 10),
               (int) param->update_conn_params.status);
      break;
    }

    case ESP_GAP_BLE_NC_REQ_EVT: {
      ESP_LOGI(this->log_tag_.c_str(), "Numeric Comparison request — auto-confirming (passkey %06lu)",
               (unsigned long) param->ble_security.key_notif.passkey);
      esp_ble_confirm_reply(param->ble_security.key_notif.bd_addr, true);
      break;
    }

    case ESP_GAP_BLE_AUTH_CMPL_EVT: {
      auto &auth = param->ble_security.auth_cmpl;
      // Only handle events for our device
      if (this->parent_ == nullptr)
        break;
      auto *our_bda = this->parent_->get_remote_bda();
      if (memcmp(auth.bd_addr, our_bda, 6) != 0)
        break;

      if (auth.success) {
        // Compare the stored keys with those at connect: unchanged keys mean
        // the link was encrypted with the stored key, no new pairing. This
        // holds whoever started the handshake (bridge, brush or stack).
        uint32_t key_fp = this->bond_key_fp_for_link_(auth.bd_addr);
        bool key_reused = this->bond_key_fp_at_connect_ != 0 &&
                          key_fp == this->bond_key_fp_at_connect_;
        const char *auth_what =
            this->bond_key_fp_at_connect_ == 0
                ? "Pairing successful — new bond stored"
            : key_fp == this->bond_key_fp_at_connect_
                ? "Encrypted with the stored key — no new pairing"
                : "Paired again — new key stored";
        this->bond_key_fp_at_connect_ = key_fp;
        ESP_LOGI(this->log_tag_.c_str(),
                 "%s (%02X:%02X:%02X:%02X:%02X:%02X, auth_mode=%d)", auth_what,
                 auth.bd_addr[0], auth.bd_addr[1], auth.bd_addr[2],
                 auth.bd_addr[3], auth.bd_addr[4], auth.bd_addr[5],
                 auth.auth_mode);
        // A bond under a resolvable private address (top bits 01) only
        // reconnects if something follows the brush's next address.
        const char *resolution = address_resolution_mode();
        bool rotating = auth.addr_type == BLE_ADDR_TYPE_RANDOM &&
                        (auth.bd_addr[0] & 0xC0) == 0x40;
        if (rotating && strcmp(resolution, "ctrl") == 0) {
          ESP_LOGE(this->log_tag_.c_str(),
                   "Bonded under a rotating address on %s, which resolves "
                   "addresses in the controller — this brush will not "
                   "reconnect after this session. Add "
                   "-DCONFIG_BT_BLE_RPA_SUPPORTED=0 under esphome: build_flags "
                   "and reflash; the pairing stays valid. See %s",
                   CONFIG_IDF_TARGET, ROTATING_ADDRESS_ISSUE_URL);
        } else if (this->pair_mode_active_ &&
                   strcmp(resolution, "ctrl_priv") == 0) {
          ESP_LOGW(this->log_tag_.c_str(),
                   "Local privacy is on: the controller only learns this new "
                   "pairing at the next start, so restart the bridge once "
                   "before the brush reconnects");
        }
        this->auth_completed_ = true;
        this->rapid_disconnect_count_ = 0;
        this->auth_fail_count_ = 0;
        // Only a real new pairing after a failed re-encryption counts
        // towards the fallback; a reused stored key shows the brush
        // still has it, so start counting again.
        if (key_reused)
          this->encrypt_repairs_ = 0;
        if (this->repair_next_) {
          this->repair_next_ = false;
          if (!key_reused && ++this->encrypt_repairs_ >= 2 &&
              !this->encrypt_fallback_) {
            this->encrypt_fallback_ = true;
            ESP_LOGW(this->log_tag_.c_str(),
                     "This brush keeps rejecting re-encryption with the "
                     "stored key — pairing on every connect until the next "
                     "restart. Set 'encryption: encrypt_mitm' for this slot "
                     "to make that permanent");
          }
        }
        // Fresh bond just landed in NVS — re-read so subsequent writes use
        // AUTH_REQ_NO_MITM. bond_address_ may still be empty on a brand-
        // new pair (set a few lines below); the second refresh after assignment
        // handles that case.
        this->refresh_bond_status_();
        // Pair-mode: bond is in place. Emit pair_complete immediately so HA
        // can finish the config flow even if the brush goes to sleep before
        // service discovery completes (we used to wait for the probe-read
        // success branch, but on slow brushes that can be 30-90 s away and
        // the HA-side timer fires first). model and ble_name will be empty
        // here — HA fetches them via ble_get_info right after pair_complete.
        if (this->pair_mode_active_) {
          char identity_str[18];
          snprintf(identity_str, sizeof(identity_str),
                   "%02X:%02X:%02X:%02X:%02X:%02X",
                   auth.bd_addr[0], auth.bd_addr[1], auth.bd_addr[2],
                   auth.bd_addr[3], auth.bd_addr[4], auth.bd_addr[5]);
          this->bond_address_ = identity_str;
          // Re-check now that bond_address_ is populated — the earlier
          // refresh ran before assignment (fresh-pair case had no identity yet).
          this->refresh_bond_status_();
          this->pair_mode_active_ = false;
          this->pair_mode_until_ms_ = 0;
          this->target_mac_.clear();
          // Mode-B auto-discovery just persisted an identity → flip to "nvs".
          // YAML-pinned identities never pass through "none", so the guard is
          // a no-op for them.
          if (this->identity_source_ == IDENTITY_SOURCE_NONE) {
            this->identity_source_ = IDENTITY_SOURCE_NVS;
          }
          this->emit_status_("pair_complete", {
              {"identity_address", this->bond_address_},
              {"peer_identity", this->peer_identity_or_bond_()},
              {"identity_source", this->identity_source_},
              {"bonding", "bonded"},
              {"note", "post_auth_no_probe"},
              {"addr_res", resolution},
              {"rpa", rotating ? "true" : "false"},
          });
        }
        this->att_progress_();
        // Before the queue drains: HA's own subscribe calls parked there
        // then find the handles registered and skip instead of writing the
        // CCCDs a second time.
        this->run_deferred_resubscribe_();
        if (this->retry_read_after_auth_ && !this->pending_char_uuid_.empty()) {
          ESP_LOGI(this->log_tag_.c_str(), "Retrying read of %s after successful auth",
                   this->pending_char_uuid_.c_str());
          this->retry_read_after_auth_ = false;
          this->encryption_requested_ = false;  // allow re-arm if retry also fails
          std::string svc = this->pending_service_uuid_;
          std::string chr = this->pending_char_uuid_;
          this->read_characteristic(svc, chr);
        } else {
          // No single in-flight read was sitting on retry_read_after_auth_
          // (eager-encryption path on a bonded peer), but reads might have
          // queued while the SMP handshake held the ATT gate. Clear the
          // encryption flag so future faults can re-arm SMP, and drain
          // whatever's queued.
          this->encryption_requested_ = false;
          if (!this->pending_calls_.empty()) {
            ESP_LOGD(this->log_tag_.c_str(),
                     "AUTH_CMPL: draining %u call(s) parked during SMP",
                     (unsigned) this->pending_calls_.size());
          }
          this->drain_pending_calls_();
        }
      } else {
        ESP_LOGW(this->log_tag_.c_str(), "Authentication FAILED (reason=0x%X)", auth.fail_reason);
        this->att_progress_();
        // The handshake is over — release the ATT gate so queued calls
        // don't park until the watchdog. Reads that then hit INSUF_AUTH
        // re-arm SMP; the auth-fail counter bounds the retries.
        this->encryption_requested_ = false;
        // Subscribe anyway, as before: a link that stays up unencrypted
        // should at least try.
        this->run_deferred_resubscribe_();
        if (this->retry_read_after_auth_ && !this->pending_char_uuid_.empty()) {
          this->emit_data_(this->pending_char_uuid_, "", "auth_failed");
          this->retry_read_after_auth_ = false;
          this->pending_char_uuid_.clear();
          this->pending_service_uuid_.clear();
        }
        // Don't leave queued calls stranded — they'll likely fail too
        // (same unencrypted link) but at least HA's futures resolve.
        this->drain_pending_calls_();
        // Bluedroid has already removed the stored keys from NVS for every
        // failure but "pairing not supported" (btc_dm_ble_auth_cmpl_evt);
        // only its in-memory entry is left. Remove that too, so the bond
        // state reported to HA and the next link agree with NVS.
        if (this->last_sec_act_ == ESP_BLE_SEC_ENCRYPT && !this->pair_mode_active_) {
          // Re-encryption with the stored key failed: the brush has lost
          // its key. The next link pairs from scratch; ask for MITM there,
          // the same as firmware before the encryption option.
          ESP_LOGW(this->log_tag_.c_str(),
                   "Encryption with the stored key failed (0x%02X) — bond "
                   "removed, pairing again on the next connect",
                   auth.fail_reason);
          this->repair_next_ = true;
        }
        esp_ble_remove_bond_device(auth.bd_addr);
        // Pair-mode: user just asked to bond. Don't enter the auth-backoff
        // path — that would freeze the bridge for 60 s and effectively kill
        // pair-mode. Reset the fail counter and let parse_device pick up the
        // next advert; the pair_mode_until_ms_ timer is the real bound.
        if (this->pair_mode_active_) {
          this->encryption_requested_ = false;
          this->auth_fail_count_++;
          if (this->auth_fail_count_ < MAX_AUTH_FAILURES) {
            ESP_LOGI(this->log_tag_.c_str(),
                     "Auth-fail in pair-mode (%d/%d) — bond wiped, scanning "
                     "for next advert",
                     this->auth_fail_count_, MAX_AUTH_FAILURES);
            break;
          }
          // See fail_pair_mode_().
          ESP_LOGE(this->log_tag_.c_str(),
                   "Pair-mode auth-fail-%d — disarming, emitting pair_failed "
                   "(brush likely holds another pairing)",
                   this->auth_fail_count_);
          char reason_str[8];
          snprintf(reason_str, sizeof(reason_str), "0x%02X", auth.fail_reason);
          this->fail_pair_mode_("auth_max_failures", reason_str);
          break;
        }
        this->auth_fail_count_++;
        if (this->auth_fail_count_ >= MAX_AUTH_FAILURES) {
          ESP_LOGE(this->log_tag_.c_str(), "Too many auth failures (%d) — backing off for %lus",
                   this->auth_fail_count_, AUTH_BACKOFF_MS / 1000);
          this->backoff_until_ms_ = millis() + AUTH_BACKOFF_MS;
          this->set_enabled_(false);
          char fail_str[4], backoff_str[8];
          snprintf(fail_str, sizeof(fail_str), "%d", this->auth_fail_count_);
          snprintf(backoff_str, sizeof(backoff_str), "%lu", AUTH_BACKOFF_MS / 1000);
          this->emit_status_("auth_failed",
                              {
                                  {"fail_count", std::string(fail_str)},
                                  {"backoff_s", std::string(backoff_str)},
                              });
        }
      }
      break;
    }

    default:
      break;
  }
}

void SonicareCoordinator::att_progress_() {
  this->att_last_progress_ms_ = millis();
}

void SonicareCoordinator::drain_pending_calls_() {
  if (this->draining_)
    return;  // re-entrant call from a synchronously-failing drained call
  this->draining_ = true;
  while (!this->pending_calls_.empty() && this->connected_ &&
         this->services_discovered_ && !this->att_busy_()) {
    auto next = std::move(this->pending_calls_.front());
    this->pending_calls_.pop_front();
    next();
    // If next() started an ATT op, att_busy_() ends the loop; if it
    // failed synchronously (not_found, gatt_err, …) the loop simply
    // continues with the following entry.
  }
  this->draining_ = false;
}

esp_ble_sec_act_t SonicareCoordinator::bonded_sec_act_() const {
  if (this->repair_next_ || this->encrypt_fallback_ ||
      this->encryption_mode_ == ENCRYPTION_ENCRYPT_MITM)
    return ESP_BLE_SEC_ENCRYPT_MITM;
  return ESP_BLE_SEC_ENCRYPT;
}

const char *SonicareCoordinator::encryption_mode_name_() const {
  switch (this->encryption_mode_) {
    case ENCRYPTION_ENCRYPT_MITM:
      return "encrypt_mitm";
    case ENCRYPTION_ON_DEMAND:
      return "on_demand";
    default:
      return "encrypt";
  }
}

void SonicareCoordinator::request_encryption_(esp_ble_sec_act_t sec_act) {
  ESP_LOGD(this->log_tag_.c_str(), "Requesting encryption: %s (mode %s%s)",
           sec_act == ESP_BLE_SEC_ENCRYPT_MITM ? "encrypt_mitm" : "encrypt",
           this->encryption_mode_name_(),
           this->repair_next_      ? ", pairing again"
           : this->encrypt_fallback_ ? ", fallback after repeated key loss"
                                    : "");
  this->last_sec_act_ = sec_act;
  this->encryption_requested_ = true;
  // Stamps the ATT watchdog: the SMP handshake now holds the ATT gate,
  // and a handshake that never completes must not park the queue forever.
  this->att_progress_();
  this->apply_smp_params_();
  esp_ble_set_encryption(this->parent_->get_remote_bda(), sec_act);
}

void SonicareCoordinator::read_characteristic(const std::string &service_uuid,
                                                const std::string &char_uuid) {
  if (!this->connected_) {
    ESP_LOGW(this->log_tag_.c_str(), "Cannot read: not connected");
    this->emit_data_(char_uuid, "", "not_connected");
    return;
  }
  // Defer while service discovery hasn't completed or any ATT operation
  // is in flight (see att_busy_): only one ATT request may be outstanding
  // per connection, and Bluedroid has been observed to lose the response
  // of an operation racing another one (read vs. CCCD burst, live-
  // reproduced three times on the shaver bridge).
  if (!this->services_discovered_ || this->att_busy_()) {
    if (this->pending_calls_.size() >= MAX_PENDING_CALLS) {
      ESP_LOGW(this->log_tag_.c_str(), "Pending queue full — dropping read for %s", char_uuid.c_str());
      this->emit_data_(char_uuid, "", "queue_full");
      return;
    }
    const char *reason =
        !this->services_discovered_       ? "awaiting service discovery"
        : this->pending_handle_ != 0      ? "another read in flight"
        : this->probe_handle_ != 0        ? "pairing probe in flight"
        : this->write_handle_ != 0        ? "write in flight"
        : (this->reg_notify_pending_ > 0 ||
           this->pending_cccd_writes_ > 0) ? "subscription writes in flight"
                                           : "SMP handshake in flight";
    ESP_LOGD(this->log_tag_.c_str(), "Queueing read of %s (%s)",
             char_uuid.c_str(), reason);
    this->pending_calls_.push_back(
        [this, service_uuid, char_uuid]() { this->read_characteristic(service_uuid, char_uuid); });
    return;
  }

  auto svc = parse_uuid(service_uuid);
  auto chr_uuid_obj = parse_uuid(char_uuid);

  auto *chr = this->parent_->get_characteristic(svc, chr_uuid_obj);
  if (chr == nullptr) {
    ESP_LOGW(this->log_tag_.c_str(), "Characteristic %s not found in service %s",
             char_uuid.c_str(), service_uuid.c_str());
    this->emit_data_(char_uuid, "", "not_found");
    // Keep the chain alive when this call was popped from the queue —
    // drain_pending_calls_ guards against re-entrancy, so this is a
    // no-op while the drain loop is already running.
    this->drain_pending_calls_();
    return;
  }

  this->pending_handle_ = chr->handle;
  this->pending_char_uuid_ = char_uuid;
  this->pending_service_uuid_ = service_uuid;
  this->att_progress_();

  ESP_LOGI(this->log_tag_.c_str(), "Reading %s (handle 0x%04X)...",
           char_uuid.c_str(), chr->handle);

  auto status = esp_ble_gattc_read_char(
      this->parent_->get_gattc_if(),
      this->parent_->get_conn_id(),
      chr->handle,
      ESP_GATT_AUTH_REQ_NONE);

  if (status != ESP_OK) {
    ESP_LOGW(this->log_tag_.c_str(), "Read request failed: %d", status);
    this->pending_handle_ = 0;
    char err_str[16];
    snprintf(err_str, sizeof(err_str), "gatt_err_%d", status);
    this->emit_data_(char_uuid, "", std::string(err_str));
    this->drain_pending_calls_();
  }
}

void SonicareCoordinator::subscribe(const std::string &service_uuid,
                                      const std::string &char_uuid) {
  if (!this->connected_) {
    ESP_LOGW(this->log_tag_.c_str(), "Cannot subscribe: not connected");
    return;
  }
  // The CCCD write triggered by this subscription shares the ATT slot —
  // issued mid-read it can cost the read its response event.
  if (!this->services_discovered_ || this->att_busy_()) {
    if (this->pending_calls_.size() >= MAX_PENDING_CALLS) {
      ESP_LOGW(this->log_tag_.c_str(), "Pending queue full — dropping subscribe for %s", char_uuid.c_str());
      return;
    }
    ESP_LOGD(this->log_tag_.c_str(), "Queueing subscribe of %s (%s)",
             char_uuid.c_str(),
             !this->services_discovered_ ? "awaiting service discovery"
                                         : "ATT operation in flight");
    this->pending_calls_.push_back(
        [this, service_uuid, char_uuid]() { this->subscribe(service_uuid, char_uuid); });
    return;
  }

  auto svc = parse_uuid(service_uuid);
  auto chr_uuid_obj = parse_uuid(char_uuid);

  auto *chr = this->parent_->get_characteristic(svc, chr_uuid_obj);
  if (chr == nullptr) {
    ESP_LOGW(this->log_tag_.c_str(), "Characteristic %s not found in service %s",
             char_uuid.c_str(), service_uuid.c_str());
    return;
  }

  // Check if already subscribed (e.g., restored after reconnect)
  if (this->notify_map_.count(chr->handle)) {
    ESP_LOGD(this->log_tag_.c_str(), "Already subscribed to %s (handle 0x%04X), skipping",
             char_uuid.c_str(), chr->handle);
    return;
  }

  uint16_t cccd_handle = this->find_cccd_handle_(chr->handle);
  this->cccd_map_[chr->handle] = cccd_handle;
  this->char_props_map_[chr->handle] = chr->properties;

  this->notify_map_[chr->handle] = char_uuid;

  // Track for auto-resubscribe after reconnect
  bool already_tracked = false;
  for (const auto &entry : this->desired_subscriptions_) {
    if (entry.first == service_uuid && entry.second == char_uuid) {
      already_tracked = true;
      break;
    }
  }
  if (!already_tracked) {
    this->desired_subscriptions_.push_back(
        std::make_pair(service_uuid, char_uuid));
  }

  ESP_LOGI(this->log_tag_.c_str(), "Subscribing to %s (handle 0x%04X, cccd 0x%04X)...",
           char_uuid.c_str(), chr->handle, cccd_handle);

  auto status = esp_ble_gattc_register_for_notify(
      this->parent_->get_gattc_if(),
      this->parent_->get_remote_bda(),
      chr->handle);

  if (status != ESP_OK) {
    ESP_LOGW(this->log_tag_.c_str(), "Subscribe failed: %d", status);
    this->notify_map_.erase(chr->handle);
    this->cccd_map_.erase(chr->handle);
  } else {
    // Arm the ATT gate synchronously: the REG_FOR_NOTIFY_EVT and the
    // CCCD write it triggers arrive asynchronously, and reads must not
    // interleave with that burst.
    this->reg_notify_pending_++;
    this->att_progress_();
  }
}

void SonicareCoordinator::unsubscribe(const std::string &service_uuid,
                                        const std::string &char_uuid) {
  if (!this->connected_) {
    ESP_LOGW(this->log_tag_.c_str(), "Cannot unsubscribe: not connected");
    return;
  }
  if (!this->services_discovered_) {
    if (this->pending_calls_.size() >= MAX_PENDING_CALLS) {
      ESP_LOGW(this->log_tag_.c_str(), "Pending queue full — dropping unsubscribe for %s", char_uuid.c_str());
      return;
    }
    ESP_LOGD(this->log_tag_.c_str(), "Queueing unsubscribe of %s until service discovery completes",
             char_uuid.c_str());
    this->pending_calls_.push_back(
        [this, service_uuid, char_uuid]() { this->unsubscribe(service_uuid, char_uuid); });
    return;
  }

  auto svc = parse_uuid(service_uuid);
  auto chr_uuid_obj = parse_uuid(char_uuid);

  auto *chr = this->parent_->get_characteristic(svc, chr_uuid_obj);
  if (chr == nullptr) {
    ESP_LOGW(this->log_tag_.c_str(), "Characteristic %s not found in service %s",
             char_uuid.c_str(), service_uuid.c_str());
    return;
  }

  // Remove from desired subscriptions (connected unsubscribe = intentional)
  for (auto it = this->desired_subscriptions_.begin();
       it != this->desired_subscriptions_.end(); ++it) {
    if (it->first == service_uuid && it->second == char_uuid) {
      this->desired_subscriptions_.erase(it);
      break;
    }
  }

  ESP_LOGI(this->log_tag_.c_str(), "Unsubscribing from %s (handle 0x%04X)...",
           char_uuid.c_str(), chr->handle);

  esp_ble_gattc_unregister_for_notify(
      this->parent_->get_gattc_if(),
      this->parent_->get_remote_bda(),
      chr->handle);

  this->notify_map_.erase(chr->handle);
}

void SonicareCoordinator::write_characteristic(const std::string &service_uuid,
                                                 const std::string &char_uuid,
                                                 const std::string &hex_data) {
  if (!this->connected_) {
    ESP_LOGW(this->log_tag_.c_str(), "Cannot write: not connected");
    return;
  }
  // Writes share the single ATT slot with reads/probe/subscribe — a
  // write racing an in-flight read is the same Bluedroid response-loss
  // class observed live for CCCD descriptor writes.
  if (!this->services_discovered_ || this->att_busy_()) {
    if (this->pending_calls_.size() >= MAX_PENDING_CALLS) {
      ESP_LOGW(this->log_tag_.c_str(), "Pending queue full — dropping write for %s", char_uuid.c_str());
      return;
    }
    ESP_LOGD(this->log_tag_.c_str(), "Queueing write of %s (%s)",
             char_uuid.c_str(),
             !this->services_discovered_ ? "awaiting service discovery"
                                         : "ATT operation in flight");
    this->pending_calls_.push_back(
        [this, service_uuid, char_uuid, hex_data]() {
          this->write_characteristic(service_uuid, char_uuid, hex_data);
        });
    return;
  }

  auto svc = parse_uuid(service_uuid);
  auto chr_uuid_obj = parse_uuid(char_uuid);

  auto *chr = this->parent_->get_characteristic(svc, chr_uuid_obj);
  if (chr == nullptr) {
    ESP_LOGW(this->log_tag_.c_str(), "Characteristic %s not found in service %s",
             char_uuid.c_str(), service_uuid.c_str());
    return;
  }

  std::vector<uint8_t> bytes;
  size_t count = hex_data.length() / 2;
  if (count == 0 || !parse_hex(hex_data, bytes, count)) {
    ESP_LOGW(this->log_tag_.c_str(), "Invalid hex data: %s", hex_data.c_str());
    return;
  }

  // Condor Phase B: the bridge owns the e50b0001 wire sequence. The channel-
  // open handshake (single byte with BIT_START 0x40) passes through and
  // rebases our counter; HA's CHANGE_IND_RESP is dropped (we answer it
  // ourselves on the notify path) without consuming a wire seq so the
  // sequence stays gap-free; every other frame gets its seq rewritten to our
  // own monotonic counter. Only the first fragment of a frame carries the
  // FE FF header, and a CHANGE_IND_RESP always fits in one packet, so
  // matching the header plus a length field that accounts for exactly the
  // rest of the write identifies it without pinning the body size — the
  // body grew from one byte to two once and must not be able to slip
  // through this filter again.
  if (char_uuid == "e50b0001-af04-4564-92ad-fef019489de6") {
    if (bytes.size() == 1 && (bytes[0] & 0x40)) {
      this->condor_wire_tx_seq_ = 1;
    } else if (bytes.size() >= 6 && bytes[1] == 0xFE && bytes[2] == 0xFF &&
               bytes[3] == 0x09 &&
               static_cast<size_t>((bytes[4] << 8) | bytes[5]) ==
                   bytes.size() - 6) {
      // We answer this ourselves on the notify path — drop it here without
      // issuing an ATT op or consuming a wire seq. No drain needed: if this
      // ran from the pending-call drain, that loop simply continues.
      // Announced once per link at INFO: a log has to be able to show that
      // the handle really sees one response per indication and not two.
      if (!this->condor_resp_drop_logged_) {
        this->condor_resp_drop_logged_ = true;
        ESP_LOGI(this->log_tag_.c_str(),
                 "Condor: answering CHANGE_INDICATION on the bridge, "
                 "suppressing the duplicate response");
      }
      ESP_LOGV(this->log_tag_.c_str(), "Condor: dropping HA CHANGE_IND_RESP");
      return;
    } else {
      bytes[0] = (bytes[0] & 0xC0) | (this->condor_wire_tx_seq_ & 0x3F);
      this->condor_wire_tx_seq_ = (this->condor_wire_tx_seq_ + 1) % 64;
    }
  }

  // Pick the write method that matches the characteristic's declared
  // properties. Default is WRITE_TYPE_RSP (legacy Sonicare chars all have
  // the WRITE bit set), but Condor's e50b0007 (Client Config) is
  // write-without-response only — using WRITE_TYPE_RSP there returns
  // ATT WRITE_NOT_PERMIT (status=3) from the brush.
  esp_gatt_write_type_t write_type = ESP_GATT_WRITE_TYPE_RSP;
  bool has_write = chr->properties & ESP_GATT_CHAR_PROP_BIT_WRITE;
  bool has_write_nr = chr->properties & ESP_GATT_CHAR_PROP_BIT_WRITE_NR;
  if (!has_write && has_write_nr) {
    write_type = ESP_GATT_WRITE_TYPE_NO_RSP;
  }

  // For bonded peers, request AUTH_REQ_NO_MITM so the stack transparently
  // re-encrypts the link from the stored bond when the peer reconnects
  // under a rotated RPA. Without this, writes to encrypted chars (Condor
  // e50b0007 after RPA rotation) fail with INSUFF_ENCRYPTION (status=15).
  // For unbonded peers (open-GATT brushes like HX6340 Kids) we must NOT
  // force encryption — those chars have no security permissions and a
  // forced upgrade would break writes that work fine without it.
  esp_gatt_auth_req_t auth_req =
      this->peer_is_bonded_ ? ESP_GATT_AUTH_REQ_NO_MITM : ESP_GATT_AUTH_REQ_NONE;

  ESP_LOGI(this->log_tag_.c_str(),
           "Writing %s (handle 0x%04X): %s (%d bytes, %s, auth=%s)",
           char_uuid.c_str(), chr->handle,
           hex_data.c_str(), bytes.size(),
           write_type == ESP_GATT_WRITE_TYPE_RSP ? "rsp" : "no_rsp",
           this->peer_is_bonded_ ? "no_mitm" : "none");

  this->write_handle_ = chr->handle;
  this->att_progress_();

  auto status = esp_ble_gattc_write_char(
      this->parent_->get_gattc_if(),
      this->parent_->get_conn_id(),
      chr->handle,
      bytes.size(),
      bytes.data(),
      write_type,
      auth_req);

  if (status != ESP_OK) {
    ESP_LOGW(this->log_tag_.c_str(), "Write request failed: %d", status);
    this->write_handle_ = 0;
    this->drain_pending_calls_();
  }
}

void SonicareCoordinator::condor_answer_change_indications_(const uint8_t *data,
                                                            uint16_t len) {
  // Strip the 1-byte transport seq header; the remainder is a fragment of the
  // framed byte stream (FE FF <type> <len_hi> <len_lo> <payload>). Reassemble
  // exactly as HA does, then answer every complete CHANGE_INDICATION (0x08).
  if (len < 2)
    return;
  auto &buf = this->condor_tx_reasm_;
  buf.insert(buf.end(), data + 1, data + len);
  while (buf.size() >= 5) {
    if (buf[0] != 0xFE || buf[1] != 0xFF) {
      // Stream desync — drop a byte and resync on the next FE FF marker.
      buf.erase(buf.begin());
      continue;
    }
    uint16_t frame_len = (static_cast<uint16_t>(buf[3]) << 8) | buf[4];
    size_t total = 5u + frame_len;
    if (buf.size() < total)
      break;  // frame still incomplete — wait for more fragments
    uint8_t msg_type = buf[2];
    buf.erase(buf.begin(), buf.begin() + total);
    if (msg_type != 0x08 /* CHANGE_INDICATION */)
      continue;

    // Resolve the e50b0001 (RX) handle lazily, like the TX_ACK handle.
    if (this->condor_rx_handle_ == 0) {
      auto svc =
          espbt::ESPBTUUID::from_raw("e50ba3c0-af04-4564-92ad-fef019489de6");
      auto rx =
          espbt::ESPBTUUID::from_raw("e50b0001-af04-4564-92ad-fef019489de6");
      auto *chr = this->parent_->get_characteristic(svc, rx);
      if (chr != nullptr) {
        this->condor_rx_handle_ = chr->handle;
        ESP_LOGI(this->log_tag_.c_str(),
                 "Condor auto CHANGE_IND_RESP enabled (handle 0x%04X)",
                 this->condor_rx_handle_);
      }
    }
    if (this->condor_rx_handle_ == 0)
      continue;

    // The response body is two bytes — a status byte followed by a reserved
    // zero — which is the form the handle answers to. Handles differ in how
    // much they tolerate here: a one-byte body passes on some and is refused
    // on others, so send the full form unconditionally.
    uint8_t resp[8] = {
        static_cast<uint8_t>(this->condor_wire_tx_seq_ & 0x3F),
        0xFE, 0xFF, 0x09, 0x00, 0x02, 0x00, 0x00};
    this->condor_wire_tx_seq_ = (this->condor_wire_tx_seq_ + 1) % 64;
    esp_gatt_auth_req_t auth_req = this->peer_is_bonded_
                                       ? ESP_GATT_AUTH_REQ_NO_MITM
                                       : ESP_GATT_AUTH_REQ_NONE;
    auto status = esp_ble_gattc_write_char(
        this->parent_->get_gattc_if(), this->parent_->get_conn_id(),
        this->condor_rx_handle_, static_cast<uint16_t>(sizeof(resp)), resp,
        ESP_GATT_WRITE_TYPE_NO_RSP, auth_req);
    if (status != ESP_OK) {
      ESP_LOGW(this->log_tag_.c_str(),
               "Auto CHANGE_IND_RESP write failed: status=%d", status);
    }
  }
  // Safety valve: never let a desynced/oversized buffer grow without bound.
  if (buf.size() > 1024)
    buf.clear();
}

void SonicareCoordinator::list_services() {
  // Every failure answers with an "error" event so HA stops waiting instead
  // of running into its timeout.
  std::string mac = this->get_device_mac();
  auto fail = [this, &mac](const char *error) {
    this->emit_(EVENT_SERVICES, {{"mac", mac}, {"error", error}});
  };
  if (this->parent_ == nullptr || !this->services_discovered_) {
    ESP_LOGW(this->log_tag_.c_str(), "list_services: not connected or service discovery incomplete");
    fail("not_connected");
    return;
  }

  esp_gatt_if_t gattc_if = this->parent_->get_gattc_if();
  uint16_t conn_id = this->parent_->get_conn_id();

  uint16_t svc_count = 0;
  esp_ble_gattc_get_attr_count(gattc_if, conn_id,
                                ESP_GATT_DB_PRIMARY_SERVICE,
                                0, 0xFFFF,
                                ESP_GATT_ILLEGAL_HANDLE,
                                &svc_count);

  ESP_LOGI(this->log_tag_.c_str(), "Listing %u service(s) on %s", svc_count, mac.c_str());

  // One event per service to keep payload size below the API frame limit.
  // HA-side aggregates by collecting all events with matching mac until
  // service_index == service_count - 1 (or by short timeout).
  char count_buf[8];
  snprintf(count_buf, sizeof(count_buf), "%u", (unsigned) svc_count);

  if (svc_count == 0) {
    this->emit_(EVENT_SERVICES, {
        {"mac", mac},
        {"service_count", count_buf},
        {"service_index", "0"},
        {"service_uuid", ""},
        {"service_chars", ""},
    });
    return;
  }

  auto *services = (esp_gattc_service_elem_t *) malloc(
      svc_count * sizeof(esp_gattc_service_elem_t));
  if (services == nullptr) {
    ESP_LOGE(this->log_tag_.c_str(), "list_services: malloc failed");
    fail("no_memory");
    return;
  }

  uint16_t actual = svc_count;
  esp_err_t err = esp_ble_gattc_get_service(gattc_if, conn_id, nullptr,
                                              services, &actual, 0);
  if (err != ESP_OK) {
    ESP_LOGW(this->log_tag_.c_str(), "esp_ble_gattc_get_service failed: %d", err);
    free(services);
    fail("gattc_error");
    return;
  }

  snprintf(count_buf, sizeof(count_buf), "%u", (unsigned) actual);
  if (actual == 0) {
    // The cache emptied between the count and the read: still answer.
    free(services);
    this->emit_(EVENT_SERVICES, {
        {"mac", mac},
        {"service_count", "0"},
        {"service_index", "0"},
        {"service_uuid", ""},
        {"service_chars", ""},
    });
    return;
  }

  for (uint16_t i = 0; i < actual; i++) {
    char svc_uuid_buf[esp32_ble::UUID_STR_LEN];
    auto svc_uuid = espbt::ESPBTUUID::from_uuid(services[i].uuid);
    std::string svc_uuid_str(svc_uuid.to_str(svc_uuid_buf));

    // Enumerate characteristics within this service
    uint16_t char_count = 0;
    esp_ble_gattc_get_attr_count(gattc_if, conn_id,
                                  ESP_GATT_DB_CHARACTERISTIC,
                                  services[i].start_handle,
                                  services[i].end_handle,
                                  ESP_GATT_ILLEGAL_HANDLE,
                                  &char_count);

    std::string chars_str;
    const char *chars_error = nullptr;
    if (char_count > 0) {
      auto *chars = (esp_gattc_char_elem_t *) malloc(
          char_count * sizeof(esp_gattc_char_elem_t));
      if (chars != nullptr) {
        uint16_t actual_chars = char_count;
        esp_err_t cerr = esp_ble_gattc_get_all_char(
            gattc_if, conn_id,
            services[i].start_handle, services[i].end_handle,
            chars, &actual_chars, 0);
        if (cerr == ESP_OK) {
          for (uint16_t j = 0; j < actual_chars; j++) {
            char chr_uuid_buf[esp32_ble::UUID_STR_LEN];
            auto chr_uuid = espbt::ESPBTUUID::from_uuid(chars[j].uuid);
            if (!chars_str.empty())
              chars_str += ",";
            chars_str += chr_uuid.to_str(chr_uuid_buf);
            uint8_t props = chars[j].properties;
            std::string p;
            if (props & ESP_GATT_CHAR_PROP_BIT_READ)     p += "R";
            if (props & ESP_GATT_CHAR_PROP_BIT_WRITE)    p += "W";
            if (props & ESP_GATT_CHAR_PROP_BIT_WRITE_NR) p += "w";
            if (props & ESP_GATT_CHAR_PROP_BIT_NOTIFY)   p += "N";
            if (props & ESP_GATT_CHAR_PROP_BIT_INDICATE) p += "I";
            // "<uuid>/<props>/<value handle hex>": the handle of the value
            // attribute (char_handle), one above the declaration handle
            // that BlueZ/bleak report. Older integrations read only the
            // first two parts.
            char handle_buf[8];
            snprintf(handle_buf, sizeof(handle_buf), "%04x",
                     (unsigned) chars[j].char_handle);
            chars_str += "/" + p + "/" + handle_buf;
          }
        } else {
          ESP_LOGW(this->log_tag_.c_str(), "esp_ble_gattc_get_all_char failed: %d", cerr);
          chars_error = "gattc_error";
        }
        free(chars);
      } else {
        ESP_LOGW(this->log_tag_.c_str(), "list_services: malloc failed for %u characteristic(s) of %s",
                 (unsigned) char_count, svc_uuid_str.c_str());
        chars_error = "no_memory";
      }
    }

    char idx_buf[8];
    snprintf(idx_buf, sizeof(idx_buf), "%u", (unsigned) i);

    ESP_LOGI(this->log_tag_.c_str(), "  [%u] %s → %s", i, svc_uuid_str.c_str(),
             chars_str.empty() ? "(no chars)" : chars_str.c_str());

    std::map<std::string, std::string> event = {
        {"mac", mac},
        {"service_count", count_buf},
        {"service_index", idx_buf},
        {"service_uuid", svc_uuid_str},
        {"service_chars", chars_str},
    };
    // The service itself was listed, but its characteristics could not be:
    // service_chars is empty.
    if (chars_error != nullptr)
      event["chars_error"] = chars_error;
    this->emit_(EVENT_SERVICES, event);
  }

  free(services);
}

std::map<std::string, std::string> SonicareCoordinator::collect_info_data() {
  char uptime_str[16];
  snprintf(uptime_str, sizeof(uptime_str), "%u", (unsigned) (millis() / 1000));

  char heap_str[16];
  snprintf(heap_str, sizeof(heap_str), "%u", (unsigned) esp_get_free_heap_size());

  char subs_str[8];
  snprintf(subs_str, sizeof(subs_str), "%u", (unsigned) this->notify_map_.size());

  char throttle_str[16];
  snprintf(throttle_str, sizeof(throttle_str), "%u", (unsigned) this->notify_throttle_ms_);

  // Check bond status
  int bond_count = esp_ble_get_bond_device_num();
  bool is_paired = false;
  if (bond_count > 0 && this->parent_ != nullptr) {
    esp_ble_bond_dev_t *bonded = (esp_ble_bond_dev_t *) malloc(
        bond_count * sizeof(esp_ble_bond_dev_t));
    if (bonded) {
      esp_ble_get_bond_device_list(&bond_count, bonded);
      auto *our_bda = this->parent_->get_remote_bda();
      for (int i = 0; i < bond_count; i++) {
        if (memcmp(bonded[i].bd_addr, our_bda, 6) == 0) {
          is_paired = true;
          // Right after boot no connection has looked the identity up yet.
          this->update_peer_identity_(bonded[i]);
          break;
        }
      }
      free(bonded);
    }
  }

  // pair_capable = standalone mode AND no persisted identity AND not connected.
  // External (Mode A) bridges have a fixed MAC in YAML and never use pair-mode.
  bool pair_capable = (this->mode_ == MODE_STANDALONE) &&
                      this->bond_address_.empty() &&
                      !this->connected_;

  std::map<std::string, std::string> info = {
      {"ble_connected", this->connected_ ? "true" : "false"},
      {"paired", is_paired ? "true" : "false"},
      {"mac", this->get_device_mac()},
      {"uptime_s", std::string(uptime_str)},
      {"free_heap", std::string(heap_str)},
      {"subscriptions", std::string(subs_str)},
      {"notify_throttle_ms", std::string(throttle_str)},
      {"encryption", this->encryption_mode_name_()},
      {"released", this->released_ ? "true" : "false"},
      {"release_remaining_s", std::to_string(this->release_remaining_s())},
      {"mode", this->mode_.empty() ? std::string(MODE_EXTERNAL) : this->mode_},
      {"identity_address", this->bond_address_},
      {"peer_identity", this->peer_identity_or_bond_()},
      {"identity_source",
       this->identity_source_.empty() ? std::string(IDENTITY_SOURCE_NONE)
                                       : this->identity_source_},
      {"pair_capable", pair_capable ? "true" : "false"},
      {"pair_mode_active", this->pair_mode_active_ ? "true" : "false"},
  };
  if (!this->remote_name_.empty()) {
    info["ble_name"] = this->remote_name_;
  }
  if (!this->model_number_.empty()) {
    info["model"] = this->model_number_;
  }

  // Build environment of the running firmware. The same bridge version
  // behaves differently depending on the underlying stack (Bluedroid fixes
  // ship via ESP-IDF), so surface both for support/diagnostics.
  info["esphome_version"] = ESPHOME_VERSION;
  info["idf_version"] = esp_get_idf_version();
  info["chip"] = CONFIG_IDF_TARGET;
  info["addr_res"] = address_resolution_mode();
#ifdef USE_ESP32_BLE_BLUEDROID_BOND_KEYS
  // ESPHome 2026.11+ links a workaround for the ESP-IDF 5.5.6 bond loss
  // (esp-idf#19286, esphome#22559), but only with the native ESP-IDF
  // toolchain and not on Windows. The IDF version alone cannot tell.
  info["bond_keys_fix"] = "true";
#endif

  ESP_LOGI(this->log_tag_.c_str(),
           "Info: v%s uptime=%ss heap=%s subs=%s name=%s model=%s",
           PHILIPS_SONICARE_VERSION, uptime_str, heap_str, subs_str,
           this->remote_name_.empty() ? "(none)" : this->remote_name_.c_str(),
           this->model_number_.empty() ? "(none)" : this->model_number_.c_str());

  return info;
}

uint16_t SonicareCoordinator::find_cccd_handle_(uint16_t char_handle) {
  // Try ESP-IDF API first — queries the GATT table directly,
  // bypassing ESPHome's potentially empty descriptor cache.
  uint16_t count = 1;
  esp_gattc_descr_elem_t result;
  memset(&result, 0, sizeof(result));
  esp_bt_uuid_t cccd_uuid;
  cccd_uuid.len = ESP_UUID_LEN_16;
  cccd_uuid.uuid.uuid16 = 0x2902;

  auto status = esp_ble_gattc_get_descr_by_char_handle(
      this->parent_->get_gattc_if(),
      this->parent_->get_conn_id(),
      char_handle,
      cccd_uuid,
      &result,
      &count);

  if (status == ESP_GATT_OK && count > 0) {
    ESP_LOGD(this->log_tag_.c_str(), "CCCD found via ESP-IDF API: handle 0x%04X for char 0x%04X",
             result.handle, char_handle);
    return result.handle;
  }

  // Fallback: handle + 1 (standard BLE layout)
  uint16_t fallback = char_handle + 1;
  ESP_LOGW(this->log_tag_.c_str(), "CCCD not found via API for char 0x%04X, using fallback 0x%04X",
           char_handle, fallback);
  return fallback;
}

uint16_t SonicareCoordinator::cccd_value_for_(uint16_t char_handle) const {
  // 0x0002 for indicate, 0x0001 for notify, 0x0003 for both.
  uint16_t cccd_val = 0x0001;
  auto props_it = this->char_props_map_.find(char_handle);
  if (props_it != this->char_props_map_.end()) {
    bool has_notify = props_it->second & ESP_GATT_CHAR_PROP_BIT_NOTIFY;
    bool has_indicate = props_it->second & ESP_GATT_CHAR_PROP_BIT_INDICATE;
    if (has_indicate && has_notify)
      cccd_val = 0x0003;
    else if (has_indicate)
      cccd_val = 0x0002;
  }
  return cccd_val;
}

void SonicareCoordinator::run_deferred_resubscribe_() {
  if (!this->resubscribe_after_auth_)
    return;
  this->resubscribe_after_auth_ = false;
  if (!this->connected_ || !this->services_discovered_)
    return;
  ESP_LOGI(this->log_tag_.c_str(), "Link encrypted — restoring %d notification subscription(s)",
           (int) this->desired_subscriptions_.size());
  this->resubscribe_all_();
}

void SonicareCoordinator::resubscribe_all_() {
  for (const auto &entry : this->desired_subscriptions_) {
    const auto &svc_uuid_str = entry.first;
    const auto &chr_uuid_str = entry.second;

    auto svc = parse_uuid(svc_uuid_str);
    auto chr_uuid = parse_uuid(chr_uuid_str);

    auto *chr = this->parent_->get_characteristic(svc, chr_uuid);
    if (chr == nullptr) {
      ESP_LOGW(this->log_tag_.c_str(), "Resubscribe: characteristic %s not found, skipping",
               chr_uuid_str.c_str());
      continue;
    }

    uint16_t cccd_handle = this->find_cccd_handle_(chr->handle);
    this->cccd_map_[chr->handle] = cccd_handle;
    this->char_props_map_[chr->handle] = chr->properties;
    this->notify_map_[chr->handle] = chr_uuid_str;

    auto status = esp_ble_gattc_register_for_notify(
        this->parent_->get_gattc_if(),
        this->parent_->get_remote_bda(),
        chr->handle);

    if (status == ESP_OK) {
      ESP_LOGI(this->log_tag_.c_str(), "Resubscribe: %s (handle 0x%04X, cccd 0x%04X)",
               chr_uuid_str.c_str(), chr->handle, cccd_handle);
      // Arm the ATT gate synchronously — the whole resubscribe burst
      // (REG_FOR_NOTIFY_EVTs + CCCD writes) resolves asynchronously,
      // and queued reads must stay deferred until it completes.
      this->reg_notify_pending_++;
      this->att_progress_();
    } else {
      ESP_LOGW(this->log_tag_.c_str(), "Resubscribe failed for %s: %d",
               chr_uuid_str.c_str(), status);
      this->notify_map_.erase(chr->handle);
      this->cccd_map_.erase(chr->handle);
    }
  }
}

}  // namespace philips_sonicare
}  // namespace esphome
