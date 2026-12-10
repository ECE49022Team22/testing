#!/usr/bin/env python3
"""Indoor demo: drive the robot from any phone (RC), or tap a point in a small arena and let it drive there
around obstacles. Live camera, LiDAR and map in the page. No GPS: position is wheels + gyro, re-set by tapping
"Set robot position" on the map whenever it drifts.

    ~/testing/.venv/bin/python ~/testing/demo_indoor/server.py                  # 10 ft x 10 ft arena, port 8200
    ~/testing/.venv/bin/python ~/testing/demo_indoor/server.py --arena 3.0 4.0  # other size, metres

Page: http://<robot>:8200/ (public through Tailscale Funnel: see README.md). Operator: the same page with
?op=<key>; the key is printed at start and kept in ~/.config/cosmo_demo_key. The operator can STOP (latched
until RESUME), end the current driver's turn, and take over at any time.

Arena frame: origin at the arena's bottom-left corner on the map, x to the right, y up, metres; heading in
radians, 0 = +x, counter-clockwise. Robot frame: x forward, y left (as in local_nav).

Safety: the wheels only turn while someone holds control and keeps sending commands (RC commands older than
0.35 s count as zero; the firmware's own 400 ms watchdog stops it if this program stalls). Driving forward is
refused when the LiDAR sees anything in the strip ahead of the bumper. Speeds are capped low for indoors.
"""
import argparse
import heapq
import json
import math
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import cv2
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path[:0] = [REPO, os.path.join(REPO, "motor_cal"), os.path.join(REPO, "nav")]
import robot_drive as rd                                       # noqa: E402
from latest_camera import LatestFrameCamera                   # noqa: E402
from lidar_odom import LIDAR_X, LIDAR_Y                       # noqa: E402
from local_nav import FOOTPRINT, RollingCostmap, scan_rays    # noqa: E402

TRACK = 0.62               # m, effective track with the rear caster (ground spin test, 20 Nov)
WHEEL_SCALE = 0.94         # effective / nominal wheel circumference (follow.py)
RC_V, RC_V_BACK, RC_W = 0.40, 0.15, 1.5        # RC limits: m/s forward, m/s backward, rad/s
GO_V, GO_W, PIVOT_W = 0.25, 1.2, 0.9           # go-to limits
CMD_TIMEOUT = 0.35         # s: an RC command older than this counts as zero
TURN_S = 90.0              # s: a driver's turn when others are waiting
IDLE_S = 15.0              # s: a driver whose page stops polling loses control
RES = 0.05                 # m, planning grid
FT = 0.3048                # m per foot
LETHAL_OBS, SOFT_OBS = 0.36, 0.65     # m from a LiDAR obstacle: forbidden / costly (robot centre; pivoting corners ~0.4)
# Chassis for masking the robot's own returns: local_nav's outline, but 6 cm longer at the back, where the open lid
# shows up (x = -0.34 m). Otherwise the map would draw a trail of fake obstacles behind the robot.
BODY = (FOOTPRINT[0] - 0.06, FOOTPRINT[1], FOOTPRINT[2], FOOTPRINT[3])
LETHAL_EDGE = 0.22         # m: the robot centre stays this far inside the arena edge
ARRIVE_M = 0.10
LOOKAHEAD = 0.35


NAV_FILE = os.path.expanduser("~/.config/cosmo_demo_nav")    # operator's navigation switch, kept across reboots


def nav_saved():
    try:
        return open(NAV_FILE).read().strip() != "off"
    except OSError:
        return True


def wrap(a):
    return (a + math.pi) % (2 * math.pi) - math.pi


# ======================================================================== planning
def plan_path(occ_xy, arena, start, goal):
    """A* on the arena grid. occ_xy: Nx2 obstacle points (arena frame). Returns (path [(x, y)...], why)."""
    W, H = arena
    nx, ny = int(math.ceil(W / RES)), int(math.ceil(H / RES))
    occ = np.zeros((ny, nx), np.uint8)
    if len(occ_xy):
        c = np.floor(occ_xy[:, 0] / RES).astype(int)
        r = np.floor(occ_xy[:, 1] / RES).astype(int)
        ok = (c >= 0) & (c < nx) & (r >= 0) & (r < ny)
        occ[r[ok], c[ok]] = 1
    d_obs = cv2.distanceTransform((1 - occ).astype(np.uint8), cv2.DIST_L2, 5) * RES if occ.any() \
        else np.full((ny, nx), 99.0, np.float32)
    xs = (np.arange(nx) + 0.5) * RES
    ys = (np.arange(ny) + 0.5) * RES
    d_edge = np.minimum.outer(np.minimum(ys, H - ys), np.minimum(xs, W - xs))
    cost = 1.0 + 8.0 * np.clip((SOFT_OBS - d_obs) / (SOFT_OBS - LETHAL_OBS), 0, 1) ** 2
    blocked = (d_obs < LETHAL_OBS) | (d_edge < LETHAL_EDGE)

    def cell(p):
        return min(ny - 1, max(0, int(p[1] / RES))), min(nx - 1, max(0, int(p[0] / RES)))
    s, g = cell(start), cell(goal)
    if blocked[g]:
        return None, ("too close to the arena edge" if d_edge[g] < LETHAL_EDGE else "too close to an obstacle")
    # the robot may start inside the blocked band (it's next to something): let it out through it, expensively
    near_start = np.zeros_like(blocked)
    near_start[max(0, s[0] - 8):s[0] + 9, max(0, s[1] - 8):s[1] + 9] = True
    passable = ~blocked | (near_start & (d_obs >= 0.12))
    cost = np.where(blocked, cost + 30.0, cost)
    steps = [(-1, 0, 1), (1, 0, 1), (0, -1, 1), (0, 1, 1), (-1, -1, 1.414), (-1, 1, 1.414), (1, -1, 1.414), (1, 1, 1.414)]
    hfun = lambda a: math.hypot(a[0] - g[0], a[1] - g[1])
    best = {s: 0.0}
    came = {}
    q = [(hfun(s), 0.0, s)]
    while q:
        _, gc, u = heapq.heappop(q)
        if u == g:
            break
        if gc > best.get(u, 1e18):
            continue
        for dr, dc, k in steps:
            v = (u[0] + dr, u[1] + dc)
            if not (0 <= v[0] < ny and 0 <= v[1] < nx) or not passable[v]:
                continue
            nc = gc + k * cost[v]
            if nc < best.get(v, 1e18):
                best[v], came[v] = nc, u
                heapq.heappush(q, (nc + hfun(v), nc, v))
    if g not in came and g != s:
        return None, "no way through: blocked by obstacles"
    cells = [g]
    while cells[-1] != s:
        cells.append(came[cells[-1]])
    cells.reverse()
    pts = [((c + 0.5) * RES, (r + 0.5) * RES) for r, c in cells]
    pts[0], pts[-1] = tuple(start[:2]), tuple(goal)

    def clear(a, b):                                   # straight line a-b stays out of the costly band
        n = max(2, int(math.dist(a, b) / (RES / 2)))
        for i in range(n + 1):
            x = a[0] + (b[0] - a[0]) * i / n
            y = a[1] + (b[1] - a[1]) * i / n
            r, c = cell((x, y))
            if blocked[r, c] or cost[r, c] > 2.0:
                return False
        return True
    out, i = [pts[0]], 0                               # string-pull: keep only the corners
    while i < len(pts) - 1:
        j = len(pts) - 1
        while j > i + 1 and not clear(pts[i], pts[j]):
            j -= 1
        out.append(pts[j])
        i = j
    return out, None


# ======================================================================== robot
class Robot:
    def __init__(self, arena, start):
        self.arena = arena
        self.lock = threading.Lock()
        print("starting the motor board, LiDAR and gyro …", flush=True)
        self.mcu = rd.Stm32()
        self.lid = rd.Lidar(); self.lid.start()
        self.imu = rd.Imu(); self.imu.start()
        t0 = time.monotonic()
        while (self.lid.scan is None or self.mcu.row is None or self.imu.t == 0) and time.monotonic() - t0 < 5:
            time.sleep(0.05)
        missing = [n for n, ok in (("LiDAR", self.lid.scan is not None), ("motor board", self.mcu.row is not None),
                                   ("gyro", self.imu.t != 0)) if not ok]
        if missing:          # keep going: the page should still come up and say what's missing; driving is
            print(f"WARNING: no data yet from: {', '.join(missing)} (driving blocked until it arrives)", flush=True)
        self.mcu.stop()
        if self.imu.t:
            xs = []
            while len(xs) < 60:
                xs.append(self.imu.gz); time.sleep(0.02)
            self.imu.bias += sum(xs) / len(xs)                # gyro bias, standing still
        # starts STOPPED: the page is public, and the robot may be on a table. The operator presses Resume.
        self.mode, self.estop, self.msg = "idle", True, "STOPPED by the operator"
        self.rc = (0.0, 0.0, 0.0)                             # v, w, time
        self.goal = self.path = None
        self.pivoting = False
        self.blocked_since = None
        self.set_pose(*start)
        self.v_cmd = self.w_cmd = 0.0
        # Navigation features (go-to, map, LiDAR, obstacle stop). Off: RC only, no LiDAR needed, and the page
        # shows nothing about them. For a demo with the LiDAR out: the operator watches instead of the guard.
        self.nav = nav_saved()
        self.stop_ev = threading.Event()
        self.events = []
        self.gyro_ok = True
        threading.Thread(target=self.loop, daemon=True).start()

    # ---- pose: wheels + gyro, in the arena frame
    def set_pose(self, x, y, h):
        with self.lock:
            self.x, self.y = x, y
            self.h_off = h - self.imu.yaw
            self.cm = RollingCostmap(size_m=10.0, res=RES, ahead_m=0.0, recenter_m=2.0, max_hit_m=6.0,
                                     max_free_m=5.0, footprint=BODY, lidar_xy=(LIDAR_X, LIDAR_Y))
            self.scan_t = 0.0
            self.path = None
            if self.mode == "goto":
                self.mode, self.goal = "idle", None
            self.msg = f"position set to ({x:.2f}, {y:.2f}) m, heading {math.degrees(h):.0f} deg"

    @property
    def h(self):
        return wrap(self.h_off + self.imu.yaw)

    def obstacles(self):
        """Occupied costmap cells as arena-frame points."""
        cm = self.cm
        if cm.x0 is None:
            return np.zeros((0, 2))
        r, c = np.nonzero(cm.occupied())
        x, y = cm.xy(r, c)
        return np.column_stack((x, y))

    def front_blocked(self, v):
        """Something in the strip ahead of the bumper (robot frame), for forward speed v."""
        scan = self.lid.scan
        if scan is None:
            return True
        d, ux, uy = scan_rays(scan)
        px, py = LIDAR_X + d * ux, LIDAR_Y + d * uy
        x1 = FOOTPRINT[1]
        reach = 0.20 + 0.8 * max(0.0, v)
        hit = (px > x1 + 0.02) & (px < x1 + reach) & (np.abs(py) < FOOTPRINT[3] + 0.04)
        return bool(hit.any())

    # ---- commands (from the web handlers)
    def command_rc(self, v, w):
        with self.lock:
            if self.mode != "rc":
                self.mode, self.goal, self.path = "rc", None, None
            self.rc = (max(-RC_V_BACK, min(RC_V, v)), max(-RC_W, min(RC_W, w)), time.monotonic())

    def command_goto(self, gx, gy):
        if not self.nav:
            return "not available"
        W, H = self.arena
        if not (0 <= gx <= W and 0 <= gy <= H):
            return "that point is outside the arena"
        with self.lock:
            path, why = plan_path(self.obstacles(), self.arena, (self.x, self.y), (gx, gy))
            if path is None:
                return f"can't go there: {why}"
            self.mode, self.goal, self.path, self.pivoting = "goto", (gx, gy), path, False
            self.plan_t, self.blocked_since = time.monotonic(), None
            self.msg = f"driving to ({gx:.2f}, {gy:.2f}) m"
            self.event("goto", goal=[round(gx, 2), round(gy, 2)])
        return None

    def set_nav(self, on):
        with self.lock:
            self.nav = bool(on)
            if not self.nav and self.mode == "goto":
                self.mode, self.goal, self.path = "idle", None, None
            self.msg = "ready"
        try:
            os.makedirs(os.path.dirname(NAV_FILE), exist_ok=True)
            open(NAV_FILE, "w").write("on" if on else "off")
        except OSError:
            pass
        self.event("nav " + ("on" if on else "off"))

    def halt(self, msg="stopped"):
        with self.lock:
            self.mode, self.goal, self.path, self.msg = "idle", None, None, msg
            self.rc = (0.0, 0.0, 0.0)

    def event(self, kind, **kw):
        self.events.append(dict(t=time.strftime("%H:%M:%S"), kind=kind, **kw))
        del self.events[:-200]

    # ---- control loop, 20 Hz
    def loop(self):
        last = time.monotonic()
        while not self.stop_ev.is_set():
            now = time.monotonic()
            dt, last = now - last, now
            try:
                self.tick(now, dt)
            except Exception as e:                       # never leave the wheels turning on a bug
                self.mcu.stop()
                self.halt(f"error: {e!r}")
                print(f"control error: {e!r}", flush=True)
            time.sleep(max(0.0, 0.05 - (time.monotonic() - now)))

    def tick(self, now, dt):
        if self.mcu.row is None or self.imu.t == 0:                     # no motor telemetry / gyro yet
            with self.lock:
                self.v_cmd = self.w_cmd = 0.0
                self.msg = "waiting for the " + ("motor board" if self.mcu.row is None else "gyro")
            self.mcu.drive(0.0, 0.0)
            return
        (ml, mr), _ = self.mcu.wheels()
        v_meas = (ml + mr) / 2 / 60 * rd.WHEEL_C * WHEEL_SCALE
        gyro_ok = now - self.imu.t < 0.15
        with self.lock:
            if not gyro_ok:                      # gyro silent (being reset): turn the heading by the wheels
                self.h_off += (mr - ml) / 60 * rd.WHEEL_C * WHEEL_SCALE / TRACK * dt
            if gyro_ok != self.gyro_ok:
                self.gyro_ok = gyro_ok
                self.event("gyro " + ("back" if gyro_ok else "silent: heading from the wheels"))
            h = self.h
            self.x += v_meas * dt * math.cos(h)
            self.y += v_meas * dt * math.sin(h)
            if self.nav and self.lid.t != self.scan_t and self.lid.scan is not None:   # new scan -> map
                self.scan_t = self.lid.t
                self.cm.update(self.lid.scan, (self.x, self.y, h))
            if gyro_ok and abs(ml) < 0.5 and abs(mr) < 0.5 and self.v_cmd == 0 and self.w_cmd == 0:
                self.imu.bias += 0.02 * self.imu.gz                              # standing still: track gyro bias

            v = w = 0.0
            lidar_ok = now - self.lid.t < 0.5 or not self.nav            # nav off: the LiDAR isn't needed
            mcu_ok = now - self.mcu.t < 0.5
            if not lidar_ok or not mcu_ok:                                # a missing sensor is the news
                self.msg = ("waiting for the LiDAR (no scans: check its power and cable)" if not lidar_ok
                            else "waiting for the motor board")
            elif self.estop:
                self.msg = "STOPPED by the operator"
            elif self.mode == "rc":
                rv, rw, rt = self.rc
                if now - rt < CMD_TIMEOUT:
                    v, w = rv, rw
                    if self.nav and v > 0 and self.front_blocked(v):
                        v, self.msg = 0.0, "obstacle ahead: forward blocked (turn or back up)"
                    else:
                        self.msg = "driving (RC)"
            elif self.mode == "goto" and self.nav:
                v, w = self.follow(now, h)
            self.v_cmd, self.w_cmd = v, w
        vl, vr = v - w * TRACK / 2, v + w * TRACK / 2
        self.mcu.drive(rd.rpm_for(vl), rd.rpm_for(vr))

    def follow(self, now, h):
        gx, gy = self.goal
        dist = math.hypot(gx - self.x, gy - self.y)
        if dist < ARRIVE_M:
            self.event("arrived", goal=[round(gx, 2), round(gy, 2)])
            self.mode, self.path, self.msg = "idle", None, f"arrived at ({gx:.2f}, {gy:.2f}) m"
            return 0.0, 0.0
        if now - self.plan_t > 0.5:                                 # replan: obstacles move, the map fills in
            path, why = plan_path(self.obstacles(), self.arena, (self.x, self.y), self.goal)
            self.plan_t = now
            if path is None:
                self.path = None
                self.blocked_since = self.blocked_since or now
                if now - self.blocked_since > 15:
                    self.mode, self.goal, self.msg = "idle", None, f"gave up: {why}"
                else:
                    self.msg = f"waiting: {why}"
                return 0.0, 0.0
            self.path, self.blocked_since = path, None
        if not self.path:
            return 0.0, 0.0
        # pure pursuit on the polyline: the point LOOKAHEAD beyond the closest point
        pts = np.array(self.path)
        seg_a, seg_b = pts[:-1], pts[1:]
        ab = seg_b - seg_a
        L = np.maximum((ab ** 2).sum(1), 1e-9)
        t = np.clip(((np.array([self.x, self.y]) - seg_a) * ab).sum(1) / L, 0, 1)
        proj = seg_a + ab * t[:, None]
        k = int(np.argmin(((proj - [self.x, self.y]) ** 2).sum(1)))
        lens = np.sqrt(L)
        s_here = lens[:k].sum() + t[k] * lens[k]
        s_tgt = min(lens.sum(), s_here + LOOKAHEAD)
        cum = np.concatenate(([0.0], np.cumsum(lens)))
        j = min(len(lens) - 1, int(np.searchsorted(cum, s_tgt, side="right") - 1))
        f = (s_tgt - cum[j]) / max(lens[j], 1e-9)
        tx, ty = seg_a[j] + ab[j] * min(1.0, f)
        err = wrap(math.atan2(ty - self.y, tx - self.x) - h)
        if self.pivoting and abs(err) < 0.20:
            self.pivoting = False
        elif not self.pivoting and abs(err) > 0.70:
            self.pivoting = True
        if self.pivoting:                                           # turn on the spot (the caster allows it)
            self.msg = f"turning toward the goal ({dist:.2f} m to go)"
            return 0.0, math.copysign(PIVOT_W, err)
        v = GO_V * (1 - 0.6 * abs(err) / 0.70)
        v = min(v, 0.08 + 0.6 * dist)
        w = max(-GO_W, min(GO_W, 2.2 * err))
        if self.front_blocked(v):
            self.blocked_since = self.blocked_since or now
            self.msg = "something in the way: waiting / re-planning"
            self.plan_t = 0.0                                       # re-plan next tick
            return 0.0, 0.0
        self.blocked_since = None
        self.msg = f"driving to ({gx:.2f}, {gy:.2f}) m: {dist:.2f} m to go"
        return v, w

    def snapshot(self, op=False):
        with self.lock:
            if not self.nav:
                g = self.mcu.row
                out = dict(mode=self.mode, estop=self.estop, msg=self.msg, nav=False,
                           v=round(self.v_cmd, 2), w=round(self.w_cmd, 2),
                           wheels=None if g is None else dict(left=round(g[6] * rd.LEFT_SIGN, 1),
                                                             right=round(g[1] * rd.RIGHT_SIGN, 1)))
                return out
            h = self.h
            scan = self.lid.scan
            pts = []
            if scan is not None:
                d, ux, uy = scan_rays(scan)
                px, py = LIDAR_X + d * ux, LIDAR_Y + d * uy
                keep = (d < 6.0) & ~self.cm.self_mask(px, py)
                px, py = px[keep][::3], py[keep][::3]
                c, s = math.cos(h), math.sin(h)
                pts = np.round(np.column_stack((self.x + c * px - s * py, self.y + s * px + c * py)), 2).tolist()
            occ = self.obstacles()
            W, H = self.arena
            occ = occ[(occ[:, 0] > -0.6) & (occ[:, 0] < W + 0.6) & (occ[:, 1] > -0.6) & (occ[:, 1] < H + 0.6)]
            g = self.mcu.row
            return dict(nav=True, pose=[round(self.x, 3), round(self.y, 3), round(h, 3)], mode=self.mode, estop=self.estop,
                        msg=self.msg, goal=self.goal, path=[[round(a, 2), round(b, 2)] for a, b in (self.path or [])],
                        pts=pts, occ=np.round(occ, 2).tolist(), arena=list(self.arena),
                        v=round(self.v_cmd, 2), w=round(self.w_cmd, 2),
                        wheels=None if g is None else dict(left=round(g[6] * rd.LEFT_SIGN, 1),
                                                          right=round(g[1] * rd.RIGHT_SIGN, 1)))

    def close(self):
        self.stop_ev.set()
        time.sleep(0.1)
        self.mcu.stop()
        self.mcu.close()
        self.imu.close()


# ======================================================================== camera (one encoder, many viewers)
class Camera:
    def __init__(self, rotate=180, fps=12):
        self.jpeg, self.seq, self.viewers, self.ok = None, 0, 0, False
        self.cond = threading.Condition()
        self.rotate, self.period = rotate, 1.0 / fps
        try:
            self.cam = LatestFrameCamera(0, 640, 480, 30)
            self.ok = True
            threading.Thread(target=self.loop, daemon=True).start()
        except Exception as e:
            print(f"camera unavailable: {e!r}", flush=True)

    def loop(self):
        while True:
            t = time.monotonic()
            if self.viewers <= 0:
                time.sleep(0.2)
                continue
            frame, _ = self.cam.read(1.0)
            if frame is None:
                continue
            if self.rotate == 180:
                frame = cv2.rotate(frame, cv2.ROTATE_180)
            frame = cv2.resize(frame, (480, 360), interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 60])
            if ok:
                with self.cond:
                    self.jpeg, self.seq = buf.tobytes(), self.seq + 1
                    self.cond.notify_all()
            time.sleep(max(0.0, self.period - (time.monotonic() - t)))


# ======================================================================== who drives
class Control:
    """One driver at a time; a queue; turns of TURN_S when someone is waiting; the operator overrides."""

    def __init__(self, on_change):
        self.lock = threading.Lock()
        self.driver, self.since, self.queue, self.seen = None, 0.0, [], {}
        self.on_change = on_change                     # called (outside the lock) whenever the driver changes

    def _changed(self, before):
        if self.driver != before:
            self.on_change()

    def touch(self, sid):
        now = time.monotonic()
        before = self.driver
        try:
            return self._touch(sid, now)
        finally:
            self._changed(before)

    def _touch(self, sid, now):
        with self.lock:
            self.seen[sid] = now
            for s in [s for s, t in self.seen.items() if now - t > IDLE_S]:     # pages that went away
                del self.seen[s]
                if s in self.queue:
                    self.queue.remove(s)
                if s == self.driver:
                    self.driver = None
            if self.driver and self.queue and now - self.since > TURN_S:
                self.driver = None                                               # turn over
            if self.driver is None and self.queue:
                self.driver, self.since = self.queue.pop(0), now
            return self.view(sid, now)

    def view(self, sid, now):
        left = max(0, TURN_S - (now - self.since)) if self.driver and self.queue else None
        return dict(you_drive=sid == self.driver, has_driver=self.driver is not None,
                    queue_pos=(self.queue.index(sid) + 1) if sid in self.queue else 0,
                    queue_len=len(self.queue), turn_left=None if left is None else round(left),
                    watchers=len(self.seen))

    def claim(self, sid, force=False):
        before = self.driver
        with self.lock:
            if force or self.driver is None:
                if sid in self.queue:
                    self.queue.remove(sid)
                self.driver, self.since = sid, time.monotonic()
            elif sid != self.driver and sid not in self.queue:
                self.queue.append(sid)
        self._changed(before)

    def release(self, sid):
        before = self.driver
        with self.lock:
            if sid == self.driver:
                self.driver = None
            if sid in self.queue:
                self.queue.remove(sid)
        self._changed(before)

    def kick(self):
        before = self.driver
        with self.lock:
            self.driver = None
        self._changed(before)

    def is_driver(self, sid):
        with self.lock:
            return sid is not None and sid == self.driver


# ======================================================================== web
def network_info():
    ips = []
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr"], capture_output=True, text=True, timeout=2).stdout
        for line in out.splitlines():
            f = line.split()
            if f[1] != "lo":
                ips.append(f"{f[1]} {f[3].split('/')[0]}")
    except Exception:
        pass
    ts = None
    try:
        st = json.loads(subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True,
                                       timeout=2).stdout)
        ts = st["Self"]["DNSName"].rstrip(".")
    except Exception:
        pass
    return dict(ips=ips, tailscale=ts, host=socket.gethostname())


def make_handler(robot, cam, ctl, op_key, page):
    net = {"info": network_info(), "t": time.monotonic()}

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def send(self, code, ctype, body, extra=()):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in extra:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def json(self, obj, code=200):
            self.send(code, "application/json", json.dumps(obj).encode())

        def args(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                try:
                    q.update(json.loads(self.rfile.read(n)))
                except ValueError:
                    pass
            return u.path, q

        def do_GET(self):
            path, q = self.args()
            if path == "/":
                return self.send(200, "text/html; charset=utf-8", page)
            if path == "/state":
                sid = q.get("sid", "")
                c = ctl.touch(sid) if sid else {}
                if time.monotonic() - net["t"] > 30:
                    net["info"], net["t"] = network_info(), time.monotonic()
                s = robot.snapshot(q.get("op") == op_key)
                s.update(control=c, op=q.get("op") == op_key, net=net["info"], cam=cam.ok)
                if s["op"]:
                    s["events"] = robot.events[-8:]
                return self.json(s)
            if path == "/cam.mjpg":
                return self.stream()
            self.send(404, "text/plain", b"not found")

        def stream(self):
            if not cam.ok:
                return self.send(503, "text/plain", b"no camera")
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            cam.viewers += 1
            seq = -1
            try:
                while True:
                    with cam.cond:
                        cam.cond.wait_for(lambda: cam.seq != seq, timeout=2.0)
                        jpg, seq = cam.jpeg, cam.seq
                    if jpg is None:
                        continue
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                     + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                cam.viewers -= 1

        def do_POST(self):
            path, q = self.args()
            sid, op = q.get("sid"), q.get("op") == op_key
            if path.startswith("/op/"):
                if not op:
                    return self.json({"error": "operator key needed"}, 403)
                if path == "/op/stop":
                    robot.estop = True
                    robot.halt("STOPPED by the operator")
                    robot.event("estop")
                elif path == "/op/resume":
                    robot.estop = False
                    robot.halt("ready")
                    robot.event("resume")
                elif path == "/op/kick":
                    ctl.kick()
                    robot.halt("the operator ended that turn")
                elif path == "/op/nav":
                    robot.set_nav(bool(q.get("on")))
                elif path == "/op/takeover":
                    ctl.claim(sid, force=True)
                return self.json({"ok": True})
            if path == "/claim":
                ctl.claim(sid)
                return self.json({"ok": True})
            if path == "/release":
                if ctl.is_driver(sid):
                    robot.halt("ready")
                ctl.release(sid)
                return self.json({"ok": True})
            if not ctl.is_driver(sid):
                return self.json({"error": "you are not driving: tap Take control first"}, 403)
            try:
                if path == "/rc":
                    robot.command_rc(float(q.get("v", 0)), float(q.get("w", 0)))
                    return self.json({"ok": True})
                if path == "/stop":
                    robot.halt("stopped")
                    return self.json({"ok": True})
                if path in ("/setpose", "/goto") and not robot.nav:
                    return self.send(404, "text/plain", b"not found")
                if path == "/setpose":
                    robot.set_pose(float(q["x"]), float(q["y"]), float(q["h"]))
                    robot.event("setpose", pose=[round(float(q["x"]), 2), round(float(q["y"]), 2)])
                    return self.json({"ok": True})
                if path == "/goto":
                    if robot.estop:
                        return self.json({"error": "stopped by the operator"}, 409)
                    why = robot.command_goto(float(q["x"]), float(q["y"]))
                    return self.json({"error": why} if why else {"ok": True}, 409 if why else 200)
            except (KeyError, ValueError) as e:
                return self.json({"error": f"bad request: {e}"}, 400)
            self.send(404, "text/plain", b"not found")

    return H


def operator_key():
    p = os.path.expanduser("~/.config/cosmo_demo_key")
    if os.path.exists(p):
        return open(p).read().strip()
    k = secrets.token_urlsafe(6)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(os.open(p, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
        f.write(k)
    return k


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--arena", type=float, nargs=2, default=(30 * FT, 10 * FT), metavar=("W", "H"),
                    help="arena size, m (default 30 ft x 10 ft, the demo floor)")
    ap.add_argument("--start", type=float, nargs=3, default=None, metavar=("X", "Y", "HEADING_DEG"),
                    help="where the robot starts (default: bottom middle, facing up)")
    ap.add_argument("--port", type=int, default=8200)
    ap.add_argument("--unlocked", action="store_true",
                    help="start ready to drive (default: STOPPED until the operator presses Resume)")
    a = ap.parse_args()
    W, H = a.arena
    sx, sy, sh = a.start or (15 * FT, 0.0, 90.0)     # demo floor: (15 ft, 0 ft), facing up (+y)
    robot = Robot((W, H), (sx, sy, math.radians(sh)))
    if a.unlocked:
        robot.estop, robot.msg = False, "ready"
    cam = Camera()
    ctl = Control(lambda: robot.halt("control changed hands: stopped"))
    key = operator_key()
    page = open(os.path.join(HERE, "page.html"), "rb").read()
    srv = ThreadingHTTPServer(("0.0.0.0", a.port), make_handler(robot, cam, ctl, key, page))
    srv.daemon_threads = True
    info = network_info()
    print(f"arena {W:.2f} x {H:.2f} m; robot at ({sx:.2f}, {sy:.2f}) facing {sh:.0f} deg", flush=True)
    print(f"page: http://localhost:{a.port}/   " + "   ".join(f"http://{ip.split()[1]}:{a.port}/" for ip in info["ips"]),
          flush=True)
    if info["tailscale"]:
        print(f"public (Funnel): https://{info['tailscale']}/", flush=True)
    print(f"operator: add ?op={key} to the page address", flush=True)
    def on_term(*_):
        raise KeyboardInterrupt                      # stop cleanly (wheels to 0) on SIGTERM / SIGINT, also from a service
    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)            # background launches start with SIGINT ignored
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        robot.close()                                # wheels to 0, gyro closed
        print("stopped", flush=True)
        os._exit(0)                                  # skip interpreter teardown of the sensor threads (it aborts noisily)


if __name__ == "__main__":
    main()
