# BLE beacon API

While the daemon runs it owns `/dev/stpbt`, so no other tool can use the radio.
The beacon endpoints let such a tool advertise through the daemon instead, with
HID and audio devices still connected.

```
GET /beacon?data=<hex>&seconds=<s>&interval=<ms>
GET /beacon/stop
```

- `data`: the raw advertising data, hex, 1 to 31 bytes (AD structures, built by
  the caller). The daemon does not look inside it.
- `seconds`: how long to advertise, 1 to 600 (default 30).
- `interval`: advertising interval in ms, 100 to 10240 (default 1000).

The advertisement is legacy and non-connectable (`ADV_NONCONN_IND`) from the
controller's public address, so it does not affect HID connections or the
daemon's own scanning. Calling `/beacon` again while it is active replaces the
data and restarts the countdown; a caller that rotates a counter in the payload
just calls it again before the time runs out. Advertising stops at the deadline,
on `/beacon/stop`, and whenever the daemon releases the radio (stop, system
suspend).

Answers are `{"ok": true}`, or `{"ok": false, "error": ...}` for bad
parameters or when Bluetooth is stopped.
