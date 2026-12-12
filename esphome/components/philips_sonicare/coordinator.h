#pragma once

#include "esphome/components/esp32_ble_client/ble_client_base.h"
#include "esphome/components/esp32_ble_tracker/esp32_ble_tracker.h"

#include <esp_gap_ble_api.h>
#include <esp_gattc_api.h>

#include <deque>
#include <functional>
#include <map>
#include <set>
#include <string>
#include <utility>
#include <vector>

namespace esphome {
namespace philips_sonicare {

class SonicareBridge;  // forward — defined in bridge.h

// Bridge firmware version — injected at build time from the component's VERSION
// file (see __init__.py). The fallback only applies if the define is missing
// (e.g. the header is compiled outside the ESPHome codegen path).
#ifndef PHILIPS_SONICARE_BRIDGE_VERSION
#define PHILIPS_SONICARE_BRIDGE_VERSION "dev"
#endif

// HA event names — used by both Worker and Bridge
static const char *const PHILIPS_SONICARE_VERSION = PHILIPS_SONICARE_BRIDGE_VERSION;
static const char *const EVENT_STATUS = "esphome.philips_sonicare_ble_status";
static const char *const EVENT_DATA = "esphome.philips_sonicare_ble_data";
static const char *const EVENT_SERVICES = "esphome.philips_sonicare_ble_services";

// Bridge mode (reported in collect_info_data + heartbeat)
static const char *const MODE_EXTERNAL = "external";    // Mode A
static const char *const MODE_STANDALONE = "standalone"; // Mode B

// Identity-source values (reported in collect_info_data so HA can decide
// whether the bridge is reconfigurable). Mode A and Mode-B-with-YAML-MAC
// pin the identity in YAML; Mode-B auto-discovery persists it in NVS;
// "none" means the bridge is unpaired and ready for a new brush.
static const char *const IDENTITY_SOURCE_YAML = "yaml";
static const char *const IDENTITY_SOURCE_NVS = "nvs";
static const char *const IDENTITY_SOURCE_NONE = "none";

// How the link to a bonded brush is secured (YAML `encryption:`, "auto" is
// resolved at build time). See SonicareCoordinator::bonded_sec_act_().
enum EncryptionMode : uint8_t {
  ENCRYPTION_ENCRYPT,       // re-encrypt with the stored key right after MTU
  ENCRYPTION_ENCRYPT_MITM,  // ask for MITM: Bluedroid pairs again every time
  ENCRYPTION_ON_DEMAND,     // encrypt only once a read fails (pre-1.5.3 flow)
};

// BLE/GATT logic for a single Philips Sonicare brush. Mode-agnostic: works
// with any esp32_ble_client::BLEClientBase parent (external ble_client::BLEClient
// in Mode A, or our own BLEClientBase subclass in Mode B).
//
// Receives raw GAP/GATT events from the wrapper, manages subscription state,
// auth tracking and throttling. Emits HA events through SonicareBridge.
class SonicareCoordinator {
 public:
  // ── Lifecycle ─────────────────────────────────────────────────────────────
  void set_parent(esp32_ble_client::BLEClientBase *parent) { this->parent_ = parent; }
  void set_bridge(SonicareBridge *bridge) { this->bridge_ = bridge; }
  void set_set_enabled_cb(std::function<void(bool)> cb) {
    this->set_enabled_cb_ = std::move(cb);
  }
  void set_on_ready_cb(
      std::function<void(const std::string &, const std::string &)> cb) {
    this->on_ready_cb_ = std::move(cb);
  }
  void set_on_disconnect_cb(
      std::function<void(const std::string &, const std::string &)> cb) {
    this->on_disconnect_cb_ = std::move(cb);
  }
  void set_notify_throttle(uint32_t ms) { this->notify_throttle_ms_ = ms; }
  void set_encryption_mode(EncryptionMode mode) { this->encryption_mode_ = mode; }
  const char *get_encryption_mode_name() const { return this->encryption_mode_name_(); }
  // Per-instance log tag, set in to_code(): "philips_sonicare" (single-bridge)
  // or "philips_sonicare.<bridge_id>" (multi-bridge). Used by all ESP_LOG calls
  // in this class so each bridge's lines are distinguishable in the log stream
  // and the logger: filter can target a single bridge by suffix.
  void set_log_tag(const std::string &tag) { this->log_tag_ = tag; }
  // Mode + bound MAC are reported in collect_info_data / heartbeat so HA can
  // detect whether this Bridge supports the new pair-mode flow.
  void set_mode(const std::string &mode) { this->mode_ = mode; }
  void set_bond_address(const std::string &mac) { this->bond_address_ = mac; }
  // Source of the bound identity — "yaml" (Mode A or Mode B with YAML MAC),
  // "nvs" (Mode B auto-discovery, persisted), or "none" (Mode B unpaired).
  // HA's reconfigure flow uses this to detect whether the bridge can be
  // re-targeted at a different brush at runtime.
  void set_identity_source(const std::string &source) {
    this->identity_source_ = source;
  }
  const std::string &get_identity_source() const { return this->identity_source_; }
  // Called by HA service ble_pair_mode. enable=true arms UUID-scan for
  // timeout_s seconds; enable=false cancels. Only meaningful in Mode B.
  void set_pair_mode(bool enable, uint32_t timeout_s);
  // Worker (Mode B) calls this to register the pair-mode-active getter so
  // parse_device() can gate the UUID-scan branch on it.
  bool is_pair_mode_active() const { return pair_mode_active_; }
  // Called by HA service ble_unpair. Removes the BLE bond, clears any cached
  // identity address (Worker-side via callback) and disconnects.
  void unpair();
  // Called by HA service ble_unpair_mac. Removes the Bluedroid bond for an
  // explicit MAC, independent of any slot's persisted identity — recovers
  // orphaned bonds that the slot-scoped unpair() can't target. Touches only
  // the given address; leaves other slots' bonds and this slot's identity
  // untouched.
  void remove_bond_by_mac(const std::string &mac);
  // Worker registers a callback that wipes its own NVS-persisted identity and
  // resets uuid_scan_mode_ when the user requests unpair.
  void set_unpair_cb(std::function<void()> cb) {
    this->unpair_cb_ = std::move(cb);
  }
  // Worker registers a callback that persists the *current* remote address
  // as identity. Called for open-GATT brushes (HX6340/HX992X) where there's
  // no AUTH_CMPL — the bonded path saves NVS in its own gap_event_handler.
  void set_save_identity_cb(std::function<void()> cb) {
    this->save_identity_cb_ = std::move(cb);
  }
  // Discovery-only: arm UUID-scan for timeout_s seconds, emit one scan_result
  // event per unique MAC observed, then scan_complete. Does NOT connect.
  void set_scan_mode(uint32_t timeout_s);
  bool is_scan_mode_active() const { return scan_mode_active_; }
  // Worker calls this for each UUID-matching advert during scan-mode.
  // Internally deduplicates by MAC.
  void emit_scan_result(const std::string &mac,
                        const std::string &addr_type,
                        const std::string &local_name,
                        const std::string &mfr_data,
                        int rssi,
                        const std::string &service_uuid);
  // Targeted pairing: arm pair-mode but only connect to one specific MAC
  // (not the first UUID-match). MAC is normalized to "AA:BB:CC:DD:EE:FF".
  void set_pair_mac(const std::string &mac, uint32_t timeout_s);
  const std::string &get_target_mac() const { return target_mac_; }
  // Called by HA service ble_release: disconnect and stay off the brush for
  // timeout_s seconds (default 600 when 0, max 3600), or until ble_connect
  // when forever is set (timeout_s -1), so the Philips app can connect. The
  // bond stays. ble_connect, pairing, unpair, a scan or the timer end it; a
  // restart does too.
  void release(uint32_t timeout_s, bool forever);
  // Called by HA service ble_connect: end a release early.
  void end_release(const char *reason);
  bool is_released() const { return released_; }
  // Seconds left of a timed release; -1 while released until ble_connect,
  // 0 when not released.
  int32_t release_remaining_s() const;

  // ── Event entry points (from Worker) ──────────────────────────────────────
  void on_gattc_event(esp_gattc_cb_event_t event,
                       esp_gatt_if_t gattc_if,
                       esp_ble_gattc_cb_param_t *param);
  void on_gap_event(esp_gap_ble_cb_event_t event,
                     esp_ble_gap_cb_param_t *param);
  void on_loop(uint32_t now_ms);

  // ── HA service forwarding (from Bridge) ───────────────────────────────────
  void read_characteristic(const std::string &service_uuid,
                            const std::string &char_uuid);
  void subscribe(const std::string &service_uuid,
                  const std::string &char_uuid);
  void unsubscribe(const std::string &service_uuid,
                    const std::string &char_uuid);
  void write_characteristic(const std::string &service_uuid,
                             const std::string &char_uuid,
                             const std::string &hex_data);
  void list_services();  // enumerate GATT services + characteristics → HA event
  std::map<std::string, std::string> collect_info_data();
  // Adds peer_identity to an event about this slot's brush when it differs
  // from the event's mac. Brushes with a fixed address leave it out, so HA
  // reads a missing field as "same as mac". Fields already set stay.
  void add_peer_identity(std::map<std::string, std::string> &data) const;

  // ── State queries (from Bridge) ───────────────────────────────────────────
  bool is_connected() const { return connected_; }
  bool are_services_discovered() const { return services_discovered_; }
  size_t subscription_count() const { return notify_map_.size(); }
  std::string get_device_mac();
  const std::string &get_remote_name() const { return remote_name_; }
  const std::string &get_model_number() const { return model_number_; }
  uint32_t get_notify_throttle() const { return notify_throttle_ms_; }

 protected:
  // Report a discovery window that ran to its end on a passive scanner.
  // Sonicare handles carry their service UUID only in the scan response,
  // which a passive scan never asks for, so parse_device could not have
  // matched at any point. Callers check scanner_ever_active_ first.
  void warn_scanner_stayed_passive_(const char *window);

  esp32_ble_client::BLEClientBase *parent_{nullptr};
  SonicareBridge *bridge_{nullptr};
  std::string log_tag_;  // see set_log_tag() — fallback to file-scope TAG until set
  std::function<void(bool)> set_enabled_cb_;
  std::function<void(const std::string &, const std::string &)> on_ready_cb_;
  std::function<void(const std::string &, const std::string &)> on_disconnect_cb_;
  std::function<void()> unpair_cb_;
  std::function<void()> save_identity_cb_;

  // Mode B exposes its uuid_scan/identity state via these strings; Mode A
  // sets mode_=external and bond_address_=YAML-MAC at setup. collect_info_data
  // forwards them so HA can decide pair_capable.
  std::string mode_;       // MODE_EXTERNAL or MODE_STANDALONE
  // The address the bond is filed under — for a brush with a rotating address
  // one of its private addresses, new with every pairing. Persisted (NVS or
  // YAML), slot target, and key for bond lookup and removal. Empty when the
  // slot is unpaired. Reported to HA as identity_address, a name kept for
  // older integrations; the real identity is peer_identity_.
  std::string bond_address_;
  std::string identity_source_;   // IDENTITY_SOURCE_YAML / NVS / NONE
  // The identity the brush handed over during pairing, read from its bond.
  // Empty when the bond carries no usable identity.
  std::string peer_identity_;

  // Pair-mode (Mode B only): UUID-scan only happens while this is true.
  bool pair_mode_active_{false};
  uint32_t pair_mode_until_ms_{0};
  // Did the scanner run actively at any point during the current discovery
  // window? Home Assistant may open its window seconds after pair-mode is
  // armed — measured: 8 s, after its first attempts found every scanner busy
  // — so a single check right after arming proves nothing. Only "never active
  // for the whole window" is a real finding; it is what gets logged and what
  // rides along in pair_timeout so HA can tell "no brush answered" from "we
  // could never have seen one".
  bool scanner_ever_active_{false};
  // Unpair drain window: after unpair() force-disables the BLE client and wipes
  // the bond, on_loop() waits this long before re-enabling and emitting the
  // `unpaired` status — so the GAP_DISCONNECT and any in-flight notifications
  // have time to settle. Without the wait, a fast re-enable raced the disconnect
  // and could wedge the BLE stack until reboot.
  bool unpair_pending_{false};
  uint32_t unpair_until_ms_{0};
  std::string unpair_previous_mac_;
  static const uint32_t UNPAIR_DRAIN_MS = 2000;
  // Scan-only mode (Mode B only): observe but never connect.
  bool scan_mode_active_{false};
  uint32_t scan_mode_until_ms_{0};
  std::set<std::string> scan_seen_macs_;
  // Targeted pair: connect to this exact MAC instead of first UUID-match.
  // Only honored while pair_mode_active_ is true.
  std::string target_mac_;

  bool connected_{false};
  bool services_discovered_{false};
  // Pending HA-driven read. Single slot — only one GATT read can be in
  // flight per connection; concurrent requests are serialised via
  // pending_calls_ (see below).
  uint16_t pending_handle_{0};
  std::string pending_char_uuid_;
  std::string pending_service_uuid_;
  // Read deferred until pairing completes (INSUF_AUTH/ENCR → encryption →
  // retry on AUTH_CMPL success). Only one read can be in-flight at a time.
  bool retry_read_after_auth_{false};
  // Pending HA-driven characteristic write (single slot, cleared from
  // WRITE_CHAR_EVT). Gated like reads: a write racing an in-flight read
  // is the same Bluedroid response-loss class observed live for CCCD
  // descriptor writes. The Condor auto-TX_ACK write deliberately bypasses
  // this slot — it is a no-response write inside the brush's ~250 ms ack
  // window and must never queue behind other ATT traffic.
  uint16_t write_handle_{0};
  // Subscribe burst tracking. reg_notify_pending_ counts notify
  // registrations issued whose REG_FOR_NOTIFY_EVT hasn't arrived yet —
  // incremented synchronously at issue time so the gate is armed BEFORE
  // the burst's CCCD writes start (the events arrive asynchronously).
  // pending_cccd_writes_ counts issued CCCD descriptor writes awaiting
  // WRITE_DESCR_EVT. Reads racing this burst lose their READ_CHAR_EVT
  // (observed three times live on the shaver bridge).
  uint8_t reg_notify_pending_{0};
  uint8_t pending_cccd_writes_{0};
  // ATT watchdog: att_last_progress_ms_ is stamped whenever a tracked ATT
  // op starts or completes. If att_busy_() holds with no progress for
  // ATT_WATCHDOG_MS (response event lost — Bluedroid hiccup, SMP that
  // never completes, …), on_loop() force-clears all in-flight markers,
  // emits read_timeout for a stuck read and keeps the queue draining
  // instead of wedging until disconnect.
  uint32_t att_last_progress_ms_{0};
  static const uint32_t ATT_WATCHDOG_MS = 10000;
  // Re-entrancy guard for drain_pending_calls_().
  bool draining_{false};
  // Last connection interval (1.25 ms units) seen via
  // esp_ble_get_current_conn_params(). Polled on read/notify completions
  // because ESPHome's esp32_ble drops ESP_GAP_BLE_UPDATE_CONN_PARAMS_EVT
  // before it reaches component GAP handlers — the event-based path never
  // fires.
  uint16_t last_conn_interval_units_{0};
  void log_conn_params_if_changed_();

  // Cached BLE device name (read from GAP 0x2A00 after service discovery)
  uint16_t name_handle_{0};
  // Pairing probe handle (Sonicare 0x4010, read after service discovery)
  uint16_t probe_handle_{0};
  // Model number handle (Device Info 0x180A → 0x2A24, read after discovery)
  uint16_t model_handle_{0};
  std::string remote_name_;
  std::string model_number_;
  // handle -> char_uuid for active notification subscriptions
  std::map<uint16_t, std::string> notify_map_;
  // char_handle -> cccd_handle for writing notification enable
  std::map<uint16_t, uint16_t> cccd_map_;
  // char_handle -> characteristic properties (to distinguish notify vs indicate)
  std::map<uint16_t, uint8_t> char_props_map_;
  // Condor auto-TX_ACK: cached handle of e50b0004 (TX_ACK char), resolved
  // lazily on the first e50b0003 notify so we don't pay the GATT cache
  // lookup on every packet. Reset to 0 on disconnect — re-resolved against
  // the new GATT table after reconnect.
  uint16_t condor_tx_ack_handle_{0};

  // Condor Phase B — the bridge owns the e50b0001 (RX) wire sequence. It
  // rewrites the seq of every HA frame to its own monotonic counter, drops
  // HA's now-redundant CHANGE_IND_RESP, and answers each CHANGE_INDICATION
  // itself on the BLE thread (~10 ms) instead of the Wi-Fi+HA round-trip that
  // pushes the response past the brush's ~250 ms window under load (issue
  // #13, "Muster A"). HA is unaware of any of this. All reset on disconnect.
  uint16_t condor_rx_handle_{0};          // cached e50b0001 handle (lazy)
  uint8_t condor_wire_tx_seq_{1};         // 1..63 mod-64, rebased on channel open
  std::vector<uint8_t> condor_tx_reasm_;  // e50b0003 frame-reassembly buffer
  bool condor_resp_drop_logged_{false};   // announce the suppression once a link
  // Answer every complete CHANGE_INDICATION (msg_type 0x08) reassembled from
  // the e50b0003 stream with a CHANGE_IND_RESP on e50b0001.
  void condor_answer_change_indications_(const uint8_t *data, uint16_t len);

  // Subscriptions that should be restored after reconnect (service_uuid, char_uuid)
  std::vector<std::pair<std::string, std::string>> desired_subscriptions_;

  // Notification throttle: min interval between events per characteristic
  uint32_t notify_throttle_ms_{500};
  std::map<uint16_t, uint32_t> last_notify_ms_;

  // HA service calls deferred until they can run. Two reasons a call lands
  // here: (a) service discovery hasn't completed yet — HA fires
  // read/subscribe/write the moment the BLE link is up; (b) another ATT
  // operation is in flight (att_busy_) — the slots are single and
  // concurrent ops clobber each other's response routing. Drained as a
  // loop from every completion path, cleared on disconnect/unpair.
  std::deque<std::function<void()>> pending_calls_;
  static const size_t MAX_PENDING_CALLS = 64;
  // True while any ATT operation this coordinator issued is outstanding:
  // a HA-driven read, the pairing probe, a HA-driven characteristic
  // write, the subscribe burst (notify registrations awaiting their
  // REG_FOR_NOTIFY_EVT plus CCCD descriptor writes awaiting their
  // WRITE_DESCR_EVT), or an SMP handshake in flight or imminent
  // (retry_read_after_auth_ / encryption_requested_ / pending_eager_smp_
  // — reads issued on the half-encrypted link would only bounce with
  // INSUF_AUTH and churn the queue). Only one ATT request may be in flight per connection —
  // Bluedroid has been observed to lose the response of an operation
  // that races another one — so read/subscribe/write defer through
  // pending_calls_ while this holds.
  bool att_busy_() const {
    return this->pending_handle_ != 0 || this->probe_handle_ != 0 ||
           this->write_handle_ != 0 || this->reg_notify_pending_ > 0 ||
           this->pending_cccd_writes_ > 0 || this->retry_read_after_auth_ ||
           this->encryption_requested_ || this->pending_eager_smp_;
  }
  // Record ATT progress (an op started or completed) for the watchdog.
  void att_progress_();
  // Fire deferred calls from pending_calls_ until one occupies the ATT
  // slot (att_busy_) or the queue is empty. Loop, not recursion: calls
  // that fail synchronously (not_found, gatt_err) simply let the loop
  // continue with the next entry, so no completion path can strand the
  // queue. Re-entrant calls (a fired call completing synchronously and
  // invoking a drain) are no-ops via draining_.
  void drain_pending_calls_();

  // Encryption: only request after INSUF_AUTH on read (not unconditionally)
  bool encryption_requested_{false};

  // Release (ble_release): the slot stays disabled for release_duration_ms_
  // from released_at_ms_ (duration 0 = until ble_connect). Start plus
  // duration, so a release that spans the millis() wrap still lasts.
  bool released_{false};
  uint32_t released_at_ms_{0};
  uint32_t release_duration_ms_{0};
  static const uint32_t RELEASE_DEFAULT_S = 600;
  static const uint32_t RELEASE_MAX_S = 3600;
  // Every enable/disable goes through here: while released, re-enabling is
  // refused so timers (auth backoff, unpair drain) can't reconnect early.
  void set_enabled_(bool enabled);
  // Eager-SMP deferral: SEARCH_CMPL sets this for bonded peers; the
  // CFG_MTU_EVT handler then fires request_encryption_(). Running SMP
  // before MTU negotiation completes races with some brushes (HX960V
  // observed losing the pairing request → supervision timeout).
  bool pending_eager_smp_{false};
  // Set in SEARCH_CMPL when a bonded peer's link is about to be encrypted:
  // the CCCD writes of resubscribe_all_ wait for AUTH_CMPL instead of
  // bouncing off the still-plain link with INSUF_ENCRYPTION (status 15).
  // Bluedroid does not repeat those writes once the link is encrypted, so
  // a brush that does not remember its CCCDs would stay silent.
  bool resubscribe_after_auth_{false};
  void request_encryption_(esp_ble_sec_act_t sec_act);

  EncryptionMode encryption_mode_{ENCRYPTION_ENCRYPT};
  // The security action of the handshake in flight. A failed plain
  // ENCRYPT sets repair_next_ instead of removing the bond itself.
  esp_ble_sec_act_t last_sec_act_{ESP_BLE_SEC_ENCRYPT_MITM};
  // A re-encryption with the stored key failed: the next handshake
  // pairs again (MITM) instead. Cleared on the next successful AUTH_CMPL.
  bool repair_next_{false};
  // How often plain ENCRYPT failed and a fresh pairing fixed it. Once is a
  // lost key; a second time means this brush rejects plain ENCRYPT, so
  // encrypt_fallback_ keeps MITM until a restart or unpair.
  uint8_t encrypt_repairs_{0};
  bool encrypt_fallback_{false};
  // Security action for a bonded peer, per encryption_mode_ / repair_next_.
  esp_ble_sec_act_t bonded_sec_act_() const;
  const char *encryption_mode_name_() const;

  // True when the peer identity is in the ESP-IDF bond NVS. Used by
  // write_characteristic to decide auth_req: bonded → AUTH_REQ_NO_MITM
  // (lets the stack transparently re-encrypt the link from the stored
  // bond when the peer reconnects under a rotated RPA); not bonded →
  // AUTH_REQ_NONE (open-GATT brushes like HX6340 Kids must not be
  // forced into encryption). Refreshed on OPEN_EVT, on AUTH_CMPL
  // success, and after unpair().
  bool peer_is_bonded_{false};
  uint32_t bond_key_fp_at_connect_{0};
  bool bond_identity_loaded_{false};  // see on_loop()

  // Auth tracking
  bool auth_completed_{false};
  uint32_t connect_time_ms_{0};
  uint8_t rapid_disconnect_count_{0};
  // Pair-mode links the brush dropped right after our pairing request.
  uint8_t pair_drop_count_{0};
  static const uint8_t MAX_PAIR_DROPS = 4;
  // Ends pair-mode early with pair_failed {reason, fail_reason}.
  void fail_pair_mode_(const char *reason, const std::string &fail_reason);
  static const uint8_t MAX_RAPID_DISCONNECTS = 3;
  static const uint32_t RAPID_DISCONNECT_THRESHOLD_MS = 5000;

  // Auth failure backoff: disable reconnection after repeated failures
  uint8_t auth_fail_count_{0};
  uint32_t backoff_until_ms_{0};
  static const uint8_t MAX_AUTH_FAILURES = 3;
  static const uint32_t AUTH_BACKOFF_MS = 60000;  // 60 seconds

  // Helpers
  void resubscribe_all_();
  // Runs resubscribe_all_ if SEARCH_CMPL deferred it (resubscribe_after_auth_).
  void run_deferred_resubscribe_();
  void apply_smp_params_();
  // Re-checks the ESP-IDF bond NVS for an entry matching bond_address_
  // and caches the result in peer_is_bonded_. Safe to call when
  // bond_address_ is empty (will set peer_is_bonded_ = false).
  void refresh_bond_status_();
  // Takes peer_identity_ from a bond list entry of this brush.
  void update_peer_identity_(const esp_ble_bond_dev_t &bond);
  // Fingerprint of the stored link keys for `bda` (0 = no bond). Compared
  // across AUTH_CMPL to tell a re-encryption from a new pairing: ESPHome
  // drops ESP_GAP_BLE_KEY_EVT, so this is the only cheap signal.
  uint32_t bond_key_fp_(const uint8_t *bda) const;
  // bond_key_fp_ under bond_address_ if a bond is filed there, else under
  // the link address.
  uint32_t bond_key_fp_for_link_(const uint8_t *link_bda) const;
  // peer_identity_, or bond_address_ when the bond has no identity of
  // its own (fixed-address brushes, open-GATT brushes without a bond).
  const std::string &peer_identity_or_bond_() const {
    return this->peer_identity_.empty() ? this->bond_address_ : this->peer_identity_;
  }
  uint16_t find_cccd_handle_(uint16_t char_handle);
  // CCCD payload for a characteristic: notify, indicate, or both.
  uint16_t cccd_value_for_(uint16_t char_handle) const;
  void emit_(const std::string &event_type,
              const std::map<std::string, std::string> &data);
  void emit_status_(const std::string &status,
                     std::map<std::string, std::string> extra = {});
  void emit_data_(const std::string &uuid,
                   const std::string &payload,
                   const std::string &error = "");
};

}  // namespace philips_sonicare
}  // namespace esphome
