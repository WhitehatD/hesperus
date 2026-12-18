"""
Hesperus — Network cameras managed by this server (the controller).

A camera runs the Hesperus device agent (firmware/ in the hesperus-v2 repo for the
D-Link DCS-5222L). The agent dials OUT to this server's device gateway over SSH and
holds a reverse tunnel open, so the server reaches the camera's own HTTPS and RTSP
without any port forward on the camera's network.

  models.py   Device rows: identity key, gateway ports, encrypted camera login
  secrets.py  Fernet encryption of camera logins at rest
  gateway.py  SSH server cameras connect to (enrolment + reverse tunnels)
  dlink.py    Driver for the D-Link DCS-5222L over its tunnel
  manager.py  Who is online, health checks, clock sync, board-command dispatch
"""
