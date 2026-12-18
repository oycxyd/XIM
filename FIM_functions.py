# -*- coding: utf-8 -*-
"""
Created on Tue Aug 15 15:29:16 2023
@author: Administrator
'All-in-one' script for CL3's XIM platform

Intended use:
    # initialise controller
    exp = Exp()
   
    # prepare .exp file and controller for 10um^2 pixel, 1mm^2 scan area
    exp.prepare('myfilename',10,10,1,1)
   
    # load the .exp and begin acquisition in MassLynx
   
    # Start the raster scan
    exp.do_full_raster()
   
    # to not break windows, close the serial ports if required
    exp.close()

Tissue survey (20x brightfield, streaming during continuous stage motion):
    exp = Exp()
    exp.survey_tissue(center=(x, y), size_mm=(10, 12), out_dir='optical ROIs/survey')
    tiles = exp.survey_plan_tiles(overlap=0.1, out_dir='optical ROIs/survey')
    exp.survey_acquire_tiles('C:/data', 'liver_20x', exposure_ms=30)   # optional
    roi = exp.survey_roi()          # bounding box for exp.prepare(...)
"""
import sys
import os
import numpy as np
from scipy.signal import convolve2d
import ctypes
import ctypes.util
import time
import datetime
import matplotlib.pyplot as plt
from PIL import Image
import pandas as pd
import socket
import tqdm

# arduino
import serial

# MM Core
from pycromanager import Core

## Z axis MFACC
#from MFACC_minimal import MFACC


SEPARATOR = "<SEPARATOR>"
BUFFER_SIZE = 1024 * 4  # 4 KB


def _init_arduino(com_port="COM9"):
    arduino = serial.Serial(com_port,9600,timeout = 0.1) # timeout = 0.1
    # trigger signal is arduino.write(b'2')
    return arduino

#def _init_Z_stage(com_port="COM6"):
#    zstage = MFACC(port=com_port)
#    print("MFACC Z stage may need homing, check it moves and has green light")
#    return zstage

def _init_pycro_core():
    core = Core()
    return core

def make_exp_file(fn,px,py, dx, dy, velocity):
    readable = f"""
pixel size ({px},{py})um^2,
image size ~({dx},{dy})mm^2
velocity {velocity}um/s
This means a time per line of ~{dx*1e3/velocity}s (plus flyback), and {int(dy*1e3/py)} or {int(dy*1e3/py)+1} lines.
"""
    print(readable)
   
    # get todays date and generate .exp filename prefix
    today = datetime.date.today()
    prefix = today.strftime('%Y_%m_%d')
    # folder where .exp will be saved
    acq_path = 'C:/Users/pjlai/Desktop/FIM CL3/XIM'
  
    # copy data from template file
    # with open('C:/MassLynx/Default.pro/Acqudb/template_negative_sensitive_10Hz.exp', 'r') as template:
    with open('C:/Users/pjlai/Desktop/FIM CL3/XIM/template_negative_sensitive_10Hz.exp', 'r') as template:
        coretxt = template.readlines()
    # generate new experiment file
    new_exp_fn = f'{acq_path}/{prefix}_{fn}.exp'
    with open(new_exp_fn,'w') as exp:
        # copy in the template contents
        exp.writelines(coretxt)
        # append custom Desi commands
        exp.writelines(f"""
                       
DesiXStart,0.0
DesiYStart,0.0
DesiXLength,{dx}
DesiXStep,{px/1e3}
DesiXRate,100
DesiYLength,{dy+0.5*py/1e3}
DesiYStep,{py/1e3}
DesiSlot,A
""")
    print(f"""New .exp file created for use in MassLynx (testing still required!):
{new_exp_fn}""")

    return new_exp_fn,px,py,dx,dy,velocity


# ==========================================================================
# Streaming tissue survey (camera streams while the XY stage moves continuously)
# Tested offline against a simulated core only; validate on the rig first.
# ==========================================================================
import json
from scipy import ndimage as ndi

def _remove_small(mask, min_px, keep_border=False):
    """Remove connected components with fewer than min_px pixels (no scikit-image
    version dependency). keep_border=True never removes components touching the edge
    (used for hole filling, so the outside background is kept)."""
    lab, n = ndi.label(mask)
    if n == 0:
        return mask.copy()
    sizes = np.bincount(lab.ravel())
    keep = sizes >= min_px
    keep[0] = False
    if keep_border:
        edge = np.unique(np.r_[lab[0], lab[-1], lab[:, 0], lab[:, -1]])
        keep[edge[edge > 0]] = True
    return keep[lab]


# --------------------------------------------------------------------------
# thin adapter: pycromanager (Java bridge) and pymmcore(-plus) differ slightly
# --------------------------------------------------------------------------
class _IO:
    def __init__(self, core):
        self.c = core
        self.java = hasattr(core, "pop_next_tagged_image") and not hasattr(core, "popNextImage")
        self.cam = self._call("get_camera_device", "getCameraDevice")
        self.xy = self._call("get_xy_stage_device", "getXYStageDevice")

    def _call(self, snake, camel, *a):
        f = getattr(self.c, snake, None) or getattr(self.c, camel)
        return f(*a)

    def set_prop(self, dev, prop, val):
        self._call("set_property", "setProperty", dev, prop, str(val))

    def get_prop(self, dev, prop):
        return self._call("get_property", "getProperty", dev, prop)

    def has_prop(self, dev, prop):
        return bool(self._call("has_property", "hasProperty", dev, prop))

    def set_exposure(self, ms):
        self._call("set_exposure", "setExposure", float(ms))

    def snap(self):
        self._call("snap_image", "snapImage")
        ti = self._call("get_tagged_image", "getTaggedImage")
        return self._pix(ti)

    def _pix(self, ti):
        if isinstance(ti, np.ndarray):
            return ti
        tags = ti.tags
        h, w = int(tags["Height"]), int(tags["Width"])
        pix = np.asarray(ti.pix)
        if pix.size == h * w * 4:            # RGB32 colour camera -> green channel
            return pix.reshape(h, w, 4)[:, :, 1]
        return pix.reshape(h, w)

    def start_stream(self):
        self._call("start_continuous_sequence_acquisition", "startContinuousSequenceAcquisition", 0.0)

    def stop_stream(self):
        self._call("stop_sequence_acquisition", "stopSequenceAcquisition")

    def remaining(self):
        return int(self._call("get_remaining_image_count", "getRemainingImageCount"))

    def pop(self):
        """returns (image, elapsed_ms or None)"""
        ti = self._call("pop_next_tagged_image", "popNextTaggedImage")
        if isinstance(ti, np.ndarray):
            return ti, None
        tags = ti.tags
        el = None
        for k in ("ElapsedTime-ms", "ElapsedTime-ms ", "TimeElapsed-ms"):
            if k in tags:
                try:
                    el = float(tags[k]); break
                except Exception:
                    pass
        return self._pix(ti), el

    def move(self, x, y):
        self._call("set_xy_position", "setXYPosition", float(x), float(y))

    def wait(self):
        self._call("wait_for_device", "waitForDevice", self.xy)

    def busy(self):
        return bool(self._call("device_busy", "deviceBusy", self.xy))

    def pos(self):
        return float(self._call("get_x_position", "getXPosition")), float(self._call("get_y_position", "getYPosition"))


# --------------------------------------------------------------------------
class Survey:
    """Streaming brightfield tissue survey (used by Exp.survey_tissue)."""
    def __init__(self, core, px_um=0.139, binning=4, exposure_ms=2.0, speed_mm_s=5.0,
                 flip_x=False, flip_y=False, downsample=2, crop_rows=0.04,
                 tissue_thr=0.6, speed_props=("Speed X [mm/s]", "Speed Y [mm/s]"),
                 verbose=True):
        """
        px_um      : true camera pixel size at binning 1 (your calibration 0.139; MM says 0.128).
        binning    : camera binning during the survey (less data through the bridge).
        exposure_ms: keep motion blur small: blur = speed * exposure (5 mm/s * 2 ms = 10 um).
        downsample : extra software downsampling of streamed frames before classification.
        crop_rows  : fraction of rows dropped top/bottom (dark vignetting bands).
        tissue_thr : pixel is tissue if (I - dark) / glass_reference < thr (glass ~1, tissue ~0.3).
        """
        self.io = _IO(core)
        self.px_um, self.binning, self.exposure_ms = px_um, binning, exposure_ms
        self.speed, self.flip_x, self.flip_y = speed_mm_s, flip_x, flip_y
        self.ds, self.crop_rows, self.thr, self.v = downsample, crop_rows, tissue_thr, verbose
        self.speed_props = speed_props
        self.dark = None
        self._saved = {}

    # ---------------- setup / restore ----------------
    def _setup(self):
        io = self.io
        self._saved["exposure"] = io._call("get_exposure", "getExposure")
        # never let Micro-Manager open the Core-Shutter (SC10 = MSI line shutter) while streaming
        self._saved["auto_shutter"] = io._call("get_auto_shutter", "getAutoShutter")
        io._call("set_auto_shutter", "setAutoShutter", False)
        if self.binning != 1 and io.has_prop(io.cam, "Binning"):
            self._saved["binning"] = io.get_prop(io.cam, "Binning")
            try:
                io.set_prop(io.cam, "Binning", self.binning)
            except Exception as e:
                print("could not set binning:", e, "-> using software binning"); self.ds *= self.binning; self.binning = 1
        io.set_exposure(self.exposure_ms)
        for p in self.speed_props:
            if io.has_prop(io.xy, p):
                self._saved.setdefault("speed", {})[p] = io.get_prop(io.xy, p)
                io.set_prop(io.xy, p, self.speed)

    def _restore(self):
        io = self.io
        try:
            io.set_exposure(self._saved.get("exposure", 30))
            if "auto_shutter" in self._saved:
                io._call("set_auto_shutter", "setAutoShutter", self._saved["auto_shutter"])
            if "binning" in self._saved:
                io.set_prop(io.cam, "Binning", self._saved["binning"])
            for p, v in self._saved.get("speed", {}).items():
                io.set_prop(io.xy, p, v)
        except Exception as e:
            print("restore warning:", e)

    def capture_dark(self, n=10, prompt=True):
        """Dark frame at survey binning/exposure. The SC10 is NOT used (it gates the
        MSI line), so block the brightfield light yourself when prompted."""
        io = self.io
        if prompt:
            input("Block/switch off the brightfield illumination, then press Enter ...")
        self._setup()
        try:
            self.dark = np.median(np.stack([self._prep(io.snap(), dark=False) for _ in range(n)]), 0)
        finally:
            self._restore()
        if prompt:
            input("Switch the brightfield illumination back on, then press Enter ...")
        if self.v:
            print(f"dark level {np.median(self.dark):.1f}")
        return self.dark

    # ---------------- frame preprocessing ----------------
    def _prep(self, img, dark=True):
        a = np.asarray(img, np.float32)
        c = int(round(self.crop_rows * a.shape[0]))
        if c:
            a = a[c:-c]
        d = self.ds
        if d > 1:
            h, w = (a.shape[0] // d) * d, (a.shape[1] // d) * d
            a = a[:h, :w].reshape(h // d, d, w // d, d).mean((1, 3))
        if self.flip_x:
            a = a[:, ::-1]
        if self.flip_y:
            a = a[::-1]
        if dark and self.dark is not None:
            a = a - self.dark
        return a

    # ---------------- one line of continuous motion ----------------
    def _line(self, x_from, x_to, y, frames, track, t0):
        io = self.io
        io.move(x_from, y); io.wait()
        while io.remaining():                       # discard frames from the repositioning
            io.pop()
        t_start = time.perf_counter()
        io.move(x_to, y)
        while True:
            ta = time.perf_counter(); x, yy = io.pos(); tb = time.perf_counter()
            track.append(((ta + tb) / 2 - t0, x, yy))
            n = io.remaining()
            for _ in range(n):
                img, el = io.pop()
                th = time.perf_counter() - t0
                frames.append((self._prep(img), th if el is None else el / 1000.0, el is None))
            if not io.busy() and abs(x - x_to) < 1.0:
                break
        t_end = time.perf_counter()
        for _ in range(io.remaining()):
            img, el = io.pop(); frames.append((self._prep(img), time.perf_counter() - t0 if el is None else el / 1000, el is None))
        return t_start - t0, t_end - t0

    def run(self, box, line_spacing_um=100.0, calibrate_lag=True, margin_um=None):
        """
        box: (x_min, x_max, y_min, y_max) stage um of the region to survey.
        line_spacing_um: <= frame height (~110-120 um at 20x) for full coverage;
                         larger (e.g. 300-500) for a sparse first look.
        """
        x0, x1, y0, y1 = box
        io = self.io; self._setup()
        frames, track, lines = [], [], []
        ys = np.arange(y0, y1 + 1e-6, line_spacing_um)
        try:
            io.start_stream()
            t0 = time.perf_counter()
            if calibrate_lag:   # same line forward and back -> lag
                lines.append(("cal_f", ys[0]) + self._line(x0, x1, ys[0], frames, track, t0))
                lines.append(("cal_b", ys[0]) + self._line(x1, x0, ys[0], frames, track, t0))
            for i, y in enumerate(ys):
                a, b = (x0, x1) if i % 2 == 0 else (x1, x0)
                lines.append((i, y) + self._line(a, b, y, frames, track, t0))
                if self.v:
                    print(f"line {i+1}/{len(ys)}  y={y:.0f}  frames so far {len(frames)}", end="\r")
        finally:
            io.stop_stream(); self._restore()
        stamped = [f for f in frames if not f[2]]
        res = dict(frames=frames, track=np.array(track), lines=lines, box=box,
                   line_spacing_um=line_spacing_um, frame_px_um=self.px_um * self.binning * self.ds,
                   uses_camera_clock=bool(stamped) and len(stamped) == len(frames))
        if self.v:
            dur = track[-1][0] if track else 0
            print(f"\nsurvey: {len(frames)} frames, {len(ys)} lines, {dur:.1f} s, "
                  f"{len(frames)/max(dur,1e-6):.1f} fps")
        res["lag_s"] = self.estimate_lag(res) if calibrate_lag else 0.0
        return res

    # ---------------- positions ----------------
    @staticmethod
    def _interp_pos(track, t):
        return np.interp(t, track[:, 0], track[:, 1]), np.interp(t, track[:, 0], track[:, 2])

    def _frame_times(self, res):
        # camera ElapsedTime-ms is relative to sequence start ~ host t0; any constant
        # offset/latency is absorbed by the fitted lag
        return np.array([f[1] for f in res["frames"]])

    def estimate_lag(self, res, lags_ms=np.arange(-300, 301, 5)):
        """Lag between frame timestamp and true exposure time from a forward/back pass."""
        tr, t = res["track"], self._frame_times(res)
        prof = np.array([np.median(f[0]) for f in res["frames"]])
        (_, _, fa, fb), (_, _, ba, bb) = res["lines"][0], res["lines"][1]
        F, B = (t >= fa) & (t <= fb), (t >= ba) & (t <= bb)
        if F.sum() < 5 or B.sum() < 5:
            return 0.0
        x0, x1 = res["box"][:2]; grid = np.linspace(x0, x1, 400)
        best, bl = -np.inf, 0.0
        for L in lags_ms / 1000:
            xf, _ = self._interp_pos(tr, t[F] - L); xb, _ = self._interp_pos(tr, t[B] - L)
            of, ob = np.argsort(xf), np.argsort(xb)
            pf = np.interp(grid, xf[of], prof[F][of]); pb = np.interp(grid, xb[ob], prof[B][ob])
            cc = np.corrcoef(pf, pb)[0, 1]
            if cc > best:
                best, bl = cc, L
        if self.v:
            print(f"timing lag {bl*1000:.0f} ms (fwd/back profile corr {best:.2f})")
        return float(bl)

    # ---------------- map ----------------
    def build_map(self, res, map_um=5.0, lag_s=None, close_gaps=True, min_object_um2=2000,
                  min_hole_um2=2000, glass_ref=None):
        """Paste classified frames into a stage-coordinate map (map_um per pixel)."""
        lag = res.get("lag_s", 0.0) if lag_s is None else lag_s
        frames = [f[0] for f in res["frames"]]
        t = self._frame_times(res)
        x, y = self._interp_pos(res["track"], t - lag)
        # keep frames taken during scan lines (constant y, moving in x)
        keep = np.zeros(len(frames), bool)
        for (_, yl, ta, tb) in res["lines"]:
            keep |= (t >= ta) & (t <= tb) & (np.abs(y - yl) < 2)
        if glass_ref is None:   # per-pixel glass reference from the survey itself
            stack = np.stack([frames[i] for i in np.where(keep)[0][::max(1, keep.sum() // 400)]])
            g = np.percentile(stack, 90, axis=0)
            glass_ref = ndi.gaussian_filter(g, 3)
        glass_ref = np.maximum(glass_ref, 1e-3)
        p = res["frame_px_um"]; fh, fw = frames[0].shape
        x0, x1, y0, y1 = res["box"]
        pad = max(fw, fh) * p
        X0, Y0 = x0 - pad, y0 - pad
        W = int(np.ceil((x1 - x0 + 2 * pad) / map_um)); H = int(np.ceil((y1 - y0 + 2 * pad) / map_um))
        S = np.zeros((H, W), np.float32); N = np.zeros((H, W), np.float32); I = np.zeros((H, W), np.float32)
        z = p / map_um
        for i in np.where(keep)[0]:
            r = frames[i] / glass_ref
            rs = ndi.zoom(r, z, order=1)
            ts = (ndi.gaussian_filter(rs, 1) < self.thr).astype(np.float32)
            h, w = rs.shape
            cy = int(round((y[i] - Y0) / map_um - h / 2)); cx = int(round((x[i] - X0) / map_um - w / 2))
            ya, xa = max(cy, 0), max(cx, 0); yb, xb = min(cy + h, H), min(cx + w, W)
            if yb <= ya or xb <= xa:
                continue
            sl = (slice(ya - cy, yb - cy), slice(xa - cx, xb - cx))
            S[ya:yb, xa:xb] += ts[sl]; I[ya:yb, xa:xb] += rs[sl]; N[ya:yb, xa:xb] += 1
        seen = N > 0
        prob = np.where(seen, S / np.maximum(N, 1), np.nan)
        mask = np.nan_to_num(prob) > 0.5
        if close_gaps:   # bridge the unscanned strips between sparse lines
            gap = max(1, int(np.ceil(res["line_spacing_um"] / map_um)))
            mask = ndi.binary_closing(mask, structure=np.ones((gap + 1, 3), bool))
        mask = _remove_small(mask, int(min_object_um2 / map_um ** 2))
        mask = ~_remove_small(~mask, int(min_hole_um2 / map_um ** 2), keep_border=True)
        box_px = (int((x0 - X0) / map_um), int((x1 - X0) / map_um), int((y0 - Y0) / map_um), int((y1 - Y0) / map_um))
        inner = mask[box_px[2]:box_px[3], box_px[0]:box_px[1]]
        touches = {k: bool(v.any()) for k, v in dict(left=inner[:, :2], right=inner[:, -2:], top=inner[:2], bottom=inner[-2:]).items()}
        if self.v and any(touches.values()):
            print("WARNING tissue touches survey box edge:", [k for k, v in touches.items() if v], "-> enlarge box")
        return dict(mask=mask, prob=prob, intensity=np.where(seen, I / np.maximum(N, 1), np.nan),
                    coverage=float(seen[box_px[2]:box_px[3], box_px[0]:box_px[1]].mean()),
                    origin=(X0, Y0), map_um=map_um, touches_box=touches,
                    tissue_area_mm2=float(mask.sum() * map_um ** 2 / 1e6))

    # ---------------- tiles ----------------
    def plan_tiles(self, m, overlap=0.1, frame_px=(1436, 856), margin_um=20.0, optimise_phase=True):
        """Grid of full-resolution (binning 1) 20x tiles covering the tissue mask."""
        tw, th = frame_px[0] * self.px_um, frame_px[1] * self.px_um
        sx, sy = tw * (1 - overlap), th * (1 - overlap)
        mu = m["map_um"]; X0, Y0 = m["origin"]
        mask = ndi.binary_dilation(m["mask"], iterations=max(1, int(margin_um / mu)))
        ys, xs = np.nonzero(mask)
        if len(xs) == 0:
            return []
        xmin, xmax = X0 + xs.min() * mu, X0 + xs.max() * mu
        ymin, ymax = Y0 + ys.min() * mu, Y0 + ys.max() * mu
        ii = np.cumsum(np.cumsum(np.pad(mask, ((1, 0), (1, 0))).astype(np.int32), 0), 1)

        def any_in(xa, ya):
            c0, r0 = int((xa - tw / 2 - X0) / mu), int((ya - th / 2 - Y0) / mu)
            c1, r1 = int((xa + tw / 2 - X0) / mu), int((ya + th / 2 - Y0) / mu)
            c0, r0 = max(c0, 0), max(r0, 0); c1, r1 = min(c1, mask.shape[1]), min(r1, mask.shape[0])
            if c1 <= c0 or r1 <= r0:
                return False
            return ii[r1, c1] - ii[r0, c1] - ii[r1, c0] + ii[r0, c0] > 0

        def grid(phx, phy):
            out = []
            gy = np.arange(ymin - phy, ymax + sy, sy); gx = np.arange(xmin - phx, xmax + sx, sx)
            for r, yc in enumerate(gy):
                cols = [(c, xc) for c, xc in enumerate(gx) if any_in(xc, yc)]
                if r % 2:
                    cols = cols[::-1]                    # snake order
                out += [dict(row=r, col=c, x=float(xc), y=float(yc)) for c, xc in cols]
            return out
        best = grid(0, 0)
        if optimise_phase:
            for fx in np.linspace(0, sx, 8, endpoint=False):
                for fy in np.linspace(0, sy, 8, endpoint=False):
                    g = grid(fx, fy)
                    if len(g) < len(best):
                        best = g
        if self.v:
            print(f"{len(best)} tiles ({tw:.0f} x {th:.0f} um, overlap {overlap:.0%})")
        return best

    # ---------------- outputs ----------------
    def save(self, res, m, tiles, out_dir):
        from PIL import Image
        os.makedirs(out_dir, exist_ok=True)
        I = np.nan_to_num(m["intensity"], nan=0)
        g = (np.clip(I / 1.1, 0, 1) * 255).astype(np.uint8)
        rgb = np.stack([g] * 3, -1)
        rgb[m["mask"]] = (rgb[m["mask"]] * 0.55 + np.array([255, 0, 0]) * 0.45).astype(np.uint8)
        mu = m["map_um"]; X0, Y0 = m["origin"]; tw, th = 1436 * self.px_um, 856 * self.px_um
        for t in tiles:
            c0, r0 = int((t["x"] - tw / 2 - X0) / mu), int((t["y"] - th / 2 - Y0) / mu)
            c1, r1 = int((t["x"] + tw / 2 - X0) / mu), int((t["y"] + th / 2 - Y0) / mu)
            for (a, b, cc, dd) in [(r0, r0 + 1, c0, c1), (r1 - 1, r1, c0, c1), (r0, r1, c0, c0 + 1), (r0, r1, c1 - 1, c1)]:
                rgb[max(a, 0):b, max(cc, 0):dd] = (255, 255, 0)
        Image.fromarray(rgb).save(os.path.join(out_dir, "survey_overlay.png"))
        Image.fromarray(g).save(os.path.join(out_dir, "survey_intensity.png"))
        Image.fromarray((m["mask"] * 255).astype(np.uint8)).save(os.path.join(out_dir, "survey_mask.png"))
        json.dump(dict(tiles=tiles, origin_um=m["origin"], map_um=mu, lag_s=res.get("lag_s"),
                       tissue_area_mm2=m["tissue_area_mm2"], coverage=m["coverage"], box=res["box"],
                       px_um=self.px_um), open(os.path.join(out_dir, "tiles.json"), "w"), indent=1)

    def acquire_tiles(self, tiles, directory, name, exposure_ms=30.0):
        """Acquire planned tiles with Pycro-Manager; NDTiff gets row/column axes."""
        from pycromanager import Acquisition
        events = [{"axes": {"row": t["row"], "column": t["col"]}, "x": t["x"], "y": t["y"],
                   "exposure": exposure_ms} for t in tiles]
        with Acquisition(directory=directory, name=name, show_display=False) as acq:
            acq.acquire(events)


class Exp():
    def __init__(self, init=True):
        """Initialise the shutter/arduino(MS trigger)/Zaber stage XY/MFACC stage Z.
        """
        if init:
            self.mstrig = _init_arduino()
            self.core = _init_pycro_core()
#            self.zstage = _init_Z_stage()
           
            # define convinience dictionary of units
#            self.unit_args = {'unit':Units.LENGTH_MILLIMETRES, # for lengths
#                              'velocity_unit':Units.VELOCITY_MICROMETRES_PER_SECOND}
   
    def optimise_focus(self):
        print("""You have to do this by hand. To help, you can use the following alongisde a dummy MS file.    
                Exp.toggle_shutter()
                Exp.move_z(+/- distance in mm)
              """)
   
    def shutteredline(self, distance, velocity, gap):
        self.toggle_shutter()
        self.a2.move_relative(self.distance,
                              wait_until_idle=False,
                              velocity=self.velocity,
                              **self.unit_args)
        self.toggle_shutter()
        self.a1.move_relative(self.gap,
                              **self.unit_args)
        self.a2.move_relative(-self.distance,
                              **self.unit_args)
             
    def move_new_sample(self):
        print('TODO')
   
    def move_center_sample(self):
        print('TODO')
           
    def prepare(self, exp_name,px,py,dx,dy,velocity):
        """Define experimental variables here.
        (px,py), pixel dimensions in um
        (dx,dy), scan area in mm
        velocity, X scan speed in um/s (work this out for yourself,currently assuming 10Hz acquisition)
        """
        # do some testing here possibly
        exp_fn = make_exp_file(exp_name,px, py, dx, dy, velocity)
        self.exp_fn = exp_fn[0]          # path of the new .exp (used by send_exp)
        self.px = px
        self.py = py
        self.dx = dx*1000
        x_current = self.core.get_x_position()
        self.dy = dy*1000
        self.velocity = velocity/1000
        return exp_fn
   
    def toggle_shutter(self):
        self.core.set_property("SC10","SC10 Command:", 'ens')
    def trigger_ms(self):
        self.mstrig.write(b'1')
#    def move_z(self, distance_mm):
#        self.zstage.move(distance_mm)

    def do_full_raster(self):
        self.origin = [self.core.get_x_position(),self.core.get_y_position()]
        lines = int(self.dy/(self.py)) + 1 # define number of lines
        comp = 0
        print(f'Start time: {datetime.datetime.now()}')
        while comp < lines:
            self._print_status(lines,comp)
            self.do_one_raster()
            comp += 1
        self._print_status(lines, comp) # print the 'finished' status
       
    def _print_status(self,lines,complete):
        sys.stdout.write("\r")
        sys.stdout.write(f"{complete}/{lines} done ({int(complete/lines*100)}%)")
       
    def do_one_raster(self,margin=1.05):
        # TODO: experimentally validate this, adjust timing/sleeps/stage directions as required
        # maths of triggering
        # freq = self.velocity/self.px # um/s / um
        # dt_shut = 1.0/freq
        # dt_adj = 5e-5
        # N_trig = int(self.dx/(self.px/1e3))
        # start move in x
        self.core.set_property("XYStage","Speed Y [mm/s]", float(self.velocity))
        self.core.set_xy_position(self.core.get_x_position(),self.core.get_y_position()+self.dx)

        self.toggle_shutter()

        # # do triggering
        # n_done = 0
        # time.sleep(0.001) # do we need to be careful at begining/near margin?
        # while n_done < N_trig:
        #     self.trigger_ms()
        #     time.sleep(dt_shut-dt_adj)
        #     n_done += 1
       
        time.sleep(0.25)     # fine tune parameter
        self.trigger_ms()
       
        # wait for line to finish
        while self.core.device_busy('XYStage'):
            # print('stage moving')
            continue
        self.toggle_shutter()
        time.sleep(0.03) # approx shutter responce time
        # do dy step. No velocity here, so default max is used

        # flyback
        self.core.set_property("XYStage","Speed Y [mm/s]", 10)
        print('flyback')
        self.core.set_xy_position(self.core.get_x_position(),self.core.get_y_position()-self.dx)
        time.sleep(0.25)
        while self.core.device_busy('XYStage'):
            # print('stage moving')
            continue
           
        self.core.set_xy_position(self.core.get_x_position()+self.py,self.core.get_y_position())
        while self.core.device_busy('XYStage'):
            # print('stage moving')
            continue
       
       
    def sample_unload(self):
        self.core.set_xy_position(-25000,50000)
   
    def sample_load(self):
        self.core.set_xy_position(-50000,50000)
   
   
    def single_raster(self, velocity_um_s, length_x, step_y):
        self.velocity= velocity_um_s
        margin=1.0
        self.py = step_y
        self.dx = length_x
        self.do_one_raster(margin)
       
       
    def close(self):
#        self._stage_c.close() # close stage connection
        self.mstrig.close() # close arduino connection
   
#        self.zstage.close()
        # thorlab shutter connection doesn't need to be closed
    def unload(self):
        self.a1.position = 70
        self.a2.position = 100
       
    def load(self):
        self.a1.position = 70
        self.a2.position = 60

    def smallrasterspeedy(exp, vel=100, dist=0.5):
        exp.toggle_shutter()
        time.sleep(0.1)
        exp.a1.move_relative(dist,wait_until_idle=True,velocity=vel,**exp.unit_args)
        exp.toggle_shutter()
        time.sleep(0.1)
        exp.a2.move_relative(0.02,wait_until_idle=False,velocity=vel,**exp.unit_args)
        exp.a1.move_relative(-dist,wait_until_idle=False,velocity=1000,**exp.unit_args)


    def acquire_tile(self, pixel = 0.56, overlap=10, acq_area_x = 10, acq_area_y = 10, x_flip = 1, y_flip = 1):
        self.a1.set_velocity_parameters(0,10,10)
        self.a2.set_velocity_parameters(0,10,10)
        tile_width = self.core.get_image_width()
        tile_width = tile_width*pixel/1000
        tile_height = self.core.get_image_height()
        tile_height = tile_height*pixel/1000

        ## Gridding
        grid_dims = [int(np.ceil(acq_area_x/tile_width)),int(np.ceil(acq_area_y/tile_height))]

        grid_X, grid_Y = np.meshgrid(np.arange(0,grid_dims[0]), np.arange(0,grid_dims[1]), indexing='xy')
        locs = []
        x_start = self.a1.position+np.floor(grid_dims[0]/2)*tile_width
        y_start = self.a2.position-np.floor(grid_dims[1]/2)*tile_height

        for n in range(grid_dims[0]):
            for m in range(grid_dims[1]):
                # grid.append([n,m])
                locs.append([x_start+x_flip*tile_width*n, y_start+y_flip*tile_height*m])

        start_time = time.time()
        images = []
        exposure = self.core.get_exposure()
        for n,pos in enumerate(locs):
            self.a1.position = pos[0]
            self.a2.position = pos[1]
            while self.a1.is_in_motion:
                time.sleep(exposure*1e-3)
            while self.a2.is_in_motion:
                time.sleep(exposure*1e-3)
            self.core.snap_image()
            tagged_image = self.core.get_tagged_image()
            pixels = np.reshape(tagged_image.pix,
                                newshape=[tagged_image.tags['Height'], tagged_image.tags['Width'],4])
            images.append(pixels[:,:,1])

        end_time = time.time()

        elapsed_time = end_time - start_time
        print('each tile will be '+str(np.round(tile_width,decimals=2))+' mm wide & '+str(np.round(tile_height,decimals=2))+' mm tall.')
        print(f"Acquisition finished in {elapsed_time:.2f} seconds")
        return images, locs, grid_X, grid_Y

    def stitch_tiles (self,images, scale_factor = 4, overlap=10, grid_dims = [0,0], save = True):
        perc_overlap_x = overlap
        perc_overlap_y = overlap

        x_overlap = np.round(self.core.get_image_width()/scale_factor*perc_overlap_x/100+1)
        y_overlap = np.round(self.core.get_image_height()/scale_factor*perc_overlap_y/100+1)

    
        x_size = self.core.get_image_width()/scale_factor-x_overlap+1
        y_size = self.core.get_image_height()/scale_factor-y_overlap+1
        W = np.ones((int(x_size),int(y_size)))
        K = np.ones((int(x_overlap),int(y_overlap)))/(grid_dims[0]*grid_dims[1])
        K[0,:] = 0;K[:,0] = 0;

        W1 = convolve2d(W,K, mode='full')
        # image1 = Image.fromarray(images[0])
        ImR = np.zeros((W1.shape[1]*grid_dims[1],W1.shape[0]*grid_dims[0]))
        # % ImR = zeros(round((size(W1,1)-(y_overlap-1)/2))*tile_dims(2),round((size(W1,2)-(x_overlap-1)/2))*tile_dims(1));
        try:
            n = 0
            for i1 in range(grid_dims[0]):
                for i2 in range(grid_dims[1]):
                    # print(str(n))
                    image = Image.fromarray(images[n])
                    image = image.resize((int(self.core.get_image_width()/scale_factor),int(self.core.get_image_height()/scale_factor)))
                    ImR[int(y_size)*(i2):int(y_size)*(i2)+ W1.shape[1],int(x_size)*(i1):int(x_size)*(i1)+ W1.shape[0]] = ImR[int(y_size)*(i2):int(y_size)*(i2)+ W1.shape[1],int(x_size)*(i1):int(x_size)*(i1)+ W1.shape[0]] + np.transpose(W1)*(image)
                # ImR.shape
                    n = n+1
                # ImR = Image.fromarray(ImR)
            if save:
                plt.imsave('optical ROIs/whole_tissue_'+str(datetime.date.today())+'.png', ImR, cmap='gray')
            plt.imshow(ImR,cmap = 'gray')
            return ImR
        except:
            print('Error!')

    def calculate_ROI (self,xlist = [], ylist = [],x_offset = -274, y_offset = 158, x_flip = 1, y_flip = 1):
        ROI_height = self.core.get_image_height()*self.core.get_pixel_size_um()
        ROI_width = self.core.get_image_width()*self.core.get_pixel_size_um()
        image_width = round((np.max(ylist)-np.min(ylist)+ROI_width/2)/1000,2)
        image_height = round((np.max(xlist)-np.min(xlist)+ROI_height/2)/1000,2)
        # print(x_gind)
        # print(y_gind)
        start_pos = [np.min(xlist)-x_flip*(ROI_width/2)+x_offset,np.min(ylist)-y_flip*(ROI_height/2)+y_offset]
        print('the ROI starting position will be '+str(np.round(start_pos,decimals=2))+' & the size will be ')
        print(str(image_width)+ ' mm by')
        print(str(image_height)+ 'mm')
        return start_pos, image_width, image_height

    # ------------------------------------------------------------------
    # Streaming tissue survey -> tissue map -> 20x tile list / MSI ROI
    # ------------------------------------------------------------------
    def survey_tissue(self, box=None, center=None, size_mm=(10, 10), line_spacing_um=100,
                      speed_mm_s=5, exposure_ms=2, binning=4, px_um=0.139, dark="prompt",
                      out_dir=None, map_um=5.0, **kw):
        """Find the tissue by streaming the camera during a continuous snake raster.

        box     : (x_min, x_max, y_min, y_max) in stage um, or
        center  : (x, y) stage um + size_mm (width_x, height_y); default = current position.
        line_spacing_um : <= ~110 um for full coverage at 20x; 300-500 for a quick look.
        dark    : "prompt" (block the lamp when asked), a number (counts), an array, or None.
        Returns the tissue map dict; everything is kept in self.survey.
        """
        if box is None:
            if center is None:
                center = (self.core.get_x_position(), self.core.get_y_position())
            hx, hy = size_mm[0] * 500.0, size_mm[1] * 500.0
            box = (center[0] - hx, center[0] + hx, center[1] - hy, center[1] + hy)
        sv = Survey(self.core, px_um=px_um, binning=binning, exposure_ms=exposure_ms,
                    speed_mm_s=speed_mm_s, **kw)
        if isinstance(dark, str) and dark == "prompt":
            sv.capture_dark(prompt=True)
        elif dark is not None:
            sv.dark = dark
        t0 = time.time()
        res = sv.run(box, line_spacing_um=line_spacing_um)
        self.survey = dict(sv=sv, res=res, map=None, tiles=None)   # keep raw data even if mapping fails
        m = sv.build_map(res, map_um=map_um)
        print(f"survey done in {time.time()-t0:.0f} s: tissue {m['tissue_area_mm2']:.2f} mm^2, "
              f"coverage {m['coverage']:.0%}")
        self.survey = dict(sv=sv, res=res, map=m, tiles=None)
        if out_dir:
            sv.save(res, m, [], out_dir)
        return m

    def survey_build_map(self, map_um=5.0, out_dir=None, **kw):
        """Re-build the tissue map from the stored raw survey (no re-scan), e.g. with
        another tissue_thr: exp.survey['sv'].thr = 0.5; exp.survey_build_map()."""
        sv, res = self.survey["sv"], self.survey["res"]
        m = sv.build_map(res, map_um=map_um, **kw)
        self.survey["map"] = m
        print(f"tissue {m['tissue_area_mm2']:.2f} mm^2, coverage {m['coverage']:.0%}")
        if out_dir:
            sv.save(res, m, [], out_dir)
        return m

    def survey_plan_tiles(self, overlap=0.1, margin_um=20.0, out_dir=None):
        """20x tile grid covering the surveyed tissue (stage um, snake order)."""
        sv, m = self.survey["sv"], self.survey["map"]
        w, h = self.core.get_image_width(), self.core.get_image_height()
        tiles = sv.plan_tiles(m, overlap=overlap, frame_px=(w, h), margin_um=margin_um)
        self.survey["tiles"] = tiles
        if out_dir:
            sv.save(self.survey["res"], m, tiles, out_dir)
        return tiles

    def survey_acquire_tiles(self, directory, name, exposure_ms=30.0):
        """Acquire the planned tiles as NDTiff (row/column axes -> stitch_ndtiff)."""
        if not self.survey.get("tiles"):
            raise RuntimeError("run survey_plan_tiles() first")
        auto = self.core.get_auto_shutter()
        self.core.set_auto_shutter(False)      # keep the SC10 closed
        try:
            self.survey["sv"].acquire_tiles(self.survey["tiles"], directory, name, exposure_ms)
        finally:
            self.core.set_auto_shutter(auto)

    def survey_roi(self, margin_um=200.0, x_offset=-274, y_offset=158):
        """Tissue bounding box -> MSI raster start position and lengths.
        x_offset/y_offset: camera-to-laser offset (same convention as calculate_ROI; verify).
        do_one_raster scans along stage Y by self.dx and steps along stage X by py, so
        prepare(..., dx=len_stage_y_mm, dy=len_stage_x_mm, ...)."""
        m = self.survey["map"]; mu = m["map_um"]; X0, Y0 = m["origin"]
        ys, xs = np.nonzero(m["mask"])
        if len(xs) == 0:
            raise RuntimeError("no tissue in survey map")
        x_min, x_max = X0 + xs.min() * mu - margin_um, X0 + xs.max() * mu + margin_um
        y_min, y_max = Y0 + ys.min() * mu - margin_um, Y0 + ys.max() * mu + margin_um
        roi = dict(start_xy_um=(x_min + x_offset, y_min + y_offset),
                   len_stage_x_mm=round((x_max - x_min) / 1000, 3),
                   len_stage_y_mm=round((y_max - y_min) / 1000, 3))
        roi["prepare_dx_mm"], roi["prepare_dy_mm"] = roi["len_stage_y_mm"], roi["len_stage_x_mm"]
        print(f"MSI ROI start {np.round(roi['start_xy_um'], 1)} um, stage X {roi['len_stage_x_mm']} mm x "
              f"stage Y {roi['len_stage_y_mm']} mm -> prepare(name, px, py, dx={roi['prepare_dx_mm']}, "
              f"dy={roi['prepare_dy_mm']}, velocity)")
        return roi

    ## generate Archimedes' spirals and scan (96) wellplate
    # def wellplate_read(self,a = 0.1, b = 0.25, start_pos = [], x_flip = 1, y_flip = 1, wells = 96, dwell=2):
    #     theta = np.linspace(0, 10*np.pi, 40)  # Angle range
    #     r = a + b * theta
    #     x = r * np.cos(theta)
    #     y = r * np.sin(theta)

    #     if not start_pos:
    #         start_pos = [self.core.get_x_position(), self.core.get_y_position()]
    #     self.core.set_xy_position(start_pos[0],start_pos[1])
    #     # print(start_pos)

    #     if wells == 96:
    #         grid_dims = [int(8),int(12)] #96 wellplate
    #     else:
    #         grid_dims = [int(1),int(1)] #other wellplate
        
    #     grid_X, grid_Y = np.meshgrid(np.arange(0,grid_dims[0]), np.arange(0,grid_dims[1]), indexing='xy')
    #     locs = []
    #     x_start = start_pos[0]
    #     y_start = start_pos[1]

    #     for n in range(grid_dims[0]):
    #         for m in range(grid_dims[1]):
    #             locs.append([x_start+x_flip*9*n, y_start+y_flip*9*m])
    #     locs = np.array(locs, dtype=float)
    #     locs = locs.reshape(12,8,2)
    #     locs[1::2] = np.flip(locs[1::2], axis=1)
    #     locs = locs.reshape(96,2)

    #     exposure = self.core.get_exposure()
    #     for n, pos in enumerate(locs):
    #         m = 0
    #         print(f"Scanning well {n+1} ...")
    #         self.core.set_xy_position(float(pos[0]), float(pos[1]))
    #         while self.core.device_busy('XYStage'):
    #                 time.sleep(exposure*1e-3)
    #         start_time = time.time()

    #         self.toggle_shutter()
    #         time.sleep(0.03) # approx shutter responce time
            
    #         while True:
    #             self.core.set_xy_position(float(pos[0])+round(x[m],2),float(pos[1])+round(y[m],2))
    #             while self.core.device_busy('XYStage'):
    #                     time.sleep(exposure*1e-3)
    #             m = m+1
                
    #             if time.time() - start_time > dwell:
    #                 print("Next well.")
    #                 self.toggle_shutter()
    #                 time.sleep(0.03) # approx shutter responce time
    #                 break

    #     print('All done!')

    
    def wellplate_read(self, p_um=100, v = 1.7, start_pos=None, x_flip=1, y_flip=1,
                n_x=12, n_y=8, pitch=9000.0, dwell=2):
        # n_x wells along stage X, n_y along stage Y; pitch in µm (9 mm = 9000)
        theta = np.linspace(0, 10*np.pi, 40)
        def spiral_by_speed(v_um_s=1700.0, dwell=5.0, p_um=100.0, hop_um=20.0):
            L = v_um_s * dwell
            b = p_um / (2*np.pi)
            s = np.arange(0, L, hop_um)
            theta = np.sqrt(2*s/b)
            r = b * theta
            print(f"end radius {r[-1]:.0f} µm, {len(s)} hops, {hop_um/v_um_s*1e3:.0f} ms per hop")
            return r*np.cos(theta), r*np.sin(theta)
        x, y = spiral_by_speed(v_um_s = v*1000, dwell = dwell, p_um = p_um)

        if not start_pos:
            start_pos = [self.core.get_x_position(), self.core.get_y_position()]
        x0, y0 = float(start_pos[0]), float(start_pos[1])
        self.core.set_xy_position(x0, y0)

        xs = x0 + x_flip * pitch * np.arange(n_x)
        ys = y0 + y_flip * pitch * np.arange(n_y)
        print(f"X: {xs.min():.0f} to {xs.max():.0f} µm | Y: {ys.min():.0f} to {ys.max():.0f} µm")

        locs = []
        for i, xv in enumerate(xs):
            col = ys if i % 2 == 0 else ys[::-1]   # serpentine along Y
            locs += [[xv, yv] for yv in col]
        

        for n, (px, py) in enumerate(locs):
            self.core.set_property("XYStage","Speed X [mm/s]", 10)
            self.core.set_property("XYStage","Speed Y [mm/s]", 10)
            print(f"Scanning well {n+1}/{len(locs)} ...")
            self.core.set_xy_position(float(px), float(py))
            self.core.wait_for_device('XYStage')

            self.toggle_shutter()
            time.sleep(0.03)
            start_time = time.time()
            m = 0
            while time.time() - start_time < dwell:
                self.core.set_property("XYStage","Speed X [mm/s]", v)
                self.core.set_property("XYStage","Speed Y [mm/s]", v)
                self.core.set_xy_position(float(px + x[m % len(x)]),
                                        float(py + y[m % len(y)]))
                self.core.wait_for_device('XYStage')
                m += 1
            self.toggle_shutter()
            time.sleep(3)

        print("All done!")
    

    def send_file(self, filename, host, port, dest_name=None, legacy=False, timeout=10.0):
        """Send a file (e.g. the .exp from prepare) to the instrument PC.

        Default protocol (use with exp_receiver.py on the instrument PC):
            4-byte big-endian header length | JSON header {name, size, sha256} | file bytes
            receiver replies b"OK <sha256>" once the file is written and verified.
        legacy=True: old '<name><SEPARATOR><size>' + raw bytes protocol (no confirmation).
        """
        import hashlib, json as _json, struct
        with open(filename, "rb") as f:
            data = f.read()
        name = dest_name or os.path.basename(filename)
        sha = hashlib.sha256(data).hexdigest()
        print(f"[+] Connecting to {host}:{port}")
        with socket.create_connection((host, port), timeout=timeout) as s:
            print("[+] Connected.")
            if legacy:
                s.sendall(f"{name}{SEPARATOR}{len(data)}".encode())
                time.sleep(0.2)          # old receiver reads the header with a single recv()
            else:
                hdr = _json.dumps(dict(name=name, size=len(data), sha256=sha)).encode()
                s.sendall(struct.pack(">I", len(hdr)) + hdr)
            progress = tqdm.tqdm(total=len(data), desc=f"Sending {name}", unit="B",
                                 unit_scale=True, unit_divisor=1024)
            for i in range(0, len(data), BUFFER_SIZE):
                chunk = data[i:i + BUFFER_SIZE]
                s.sendall(chunk)
                progress.update(len(chunk))
            progress.close()
            if legacy:
                return True
            s.shutdown(socket.SHUT_WR)   # tell the receiver we're done
            reply = s.recv(256).decode(errors="replace").strip()
        if reply != f"OK {sha}":
            raise IOError(f"transfer not confirmed by receiver: {reply!r}")
        print(f"[+] {name} received and verified ({len(data)} bytes)")
        return True

    def send_exp(self, host, port, exp_fn=None, **kw):
        """Send the most recent .exp written by prepare() (or a given path)."""
        exp_fn = exp_fn or getattr(self, "exp_fn", None)
        if exp_fn is None:
            raise RuntimeError("no .exp yet - run exp.prepare(...) first or pass exp_fn")
        return self.send_file(exp_fn, host, port, **kw)

if __name__=='__main__':
    exp = Exp()
    exp.prepare('MB_ctrl_30um',30,30,7.5,10,300) 