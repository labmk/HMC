"""Host drivers for hmc-agent (T12). The verbs call a driver, never podman.

A driver provides: Failed, unit_paths, install_unit, restart, status, pull,
logs, put_secret, host_uid, image_tags. unit_paths(app)[0] is
always the rootful location: status reads a hand app's mode from it. quadlet.py is the only real one in S6; fake.py
backs the unit tests."""
