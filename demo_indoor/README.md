# Indoor demo: drive from any phone, or tap a point and let it drive there

`server.py` serves a phone page with the live camera, the LiDAR and an arena map (30 ft x 10 ft by default, robot starting at (15, 0) ft facing 90 deg), and two
ways to drive:

- **Drive (RC):** a hold-to-drive joystick. Forward is refused when the LiDAR sees something just ahead of the bumper.
- **Go to a point:** *1. Set robot position*: press where the robot is on the map and drag the way it faces. *2. Tap
  destination*: it plans a path round obstacles (A* on the LiDAR map, re-planned twice a second), turns on the spot
  if needed, and drives there at 0.25 m/s. Position is wheels + gyro only (no GPS indoors), so re-set it whenever the
  robot on the map drifts from the real one.

One person drives at a time. Others queue, and get 90 s turns while someone is waiting. Everyone else watches.
The **operator page** (the same address with `?op=<key>`, key in `~/.config/cosmo_demo_key`) can STOP the robot
(latched until Resume), end a turn, and take over.

## Run it
```
cd ~/testing && .venv/bin/python demo_indoor/server.py               # arena 9.14 x 3.05 m, port 8200
.venv/bin/python demo_indoor/server.py --arena 3.0 4.0 --start 0.5 0.5 90
```
Or as the boot service, if installed by `demo_net/setup_network.sh`: `sudo systemctl start|stop|status cosmo-demo`.
It holds the motor board, LiDAR and gyro: stop it before running `nav/follow.py` or the `demos/` scripts.

## Reaching it
- **Public, from any phone:** Tailscale Funnel, `https://cosmo.<tailnet>.ts.net/` (set up by
  `demo_net/setup_network.sh`; `tailscale funnel status` shows the address). Link to it from a personal website or
  print it as a QR code. A page cannot be embedded in an iframe without this URL anyway, because the robot serves the video.
- **Same network:** `http://<robot ip>:8200/`.
- **Laptop over SSH:** `ssh -L 8200:localhost:8200 sdteam22@cosmo`, then `http://localhost:8200/`.
- `?nocam` leaves out the live video (slow connections).

## Limits (on purpose, for indoors)
RC: 0.40 m/s forward, 0.15 m/s backward (no LiDAR coverage behind), 1.5 rad/s turning. Go-to: 0.25 m/s; the robot
centre stays 0.22 m inside the arena edge and 0.36 m from obstacles. The wheels stop if commands stop for 0.35 s
(and the firmware's own 400 ms watchdog), when control changes hands, and on any error in the control loop.
