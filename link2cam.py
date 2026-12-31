#!/usr/bin/env python3
"""Link2Cam - a small control + preview app for the Insta360 Link 2 on Linux.

Uses GStreamer for the live preview and v4l2-ctl (v4l-utils) for camera controls.
"""
import gi
import json
import os
import re
import subprocess
import sys
import threading
import time

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gst", "1.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Adw, GdkPixbuf, Gio, GLib, Gst, Gtk  # noqa: E402

APP_ID = "io.github.link2cam"
CONFIG_DIR = os.path.join(GLib.get_user_config_dir(), "link2cam")
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
SNAP_DIR = os.path.join(
    GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_PICTURES) or os.path.expanduser("~/Pictures"),
    "Link2",
)
DEG = 3600  # pan/tilt units are arc-seconds
NUM_PRESETS = 4


# --------------------------------------------------------------------------- device / controls

def find_device():
    """Return /dev/videoN for the Link 2's capture node."""
    env = os.environ.get("LINK2_DEVICE")
    if env:
        return env
    candidates = []
    base = "/sys/class/video4linux"
    for name in sorted(os.listdir(base) if os.path.isdir(base) else []):
        try:
            with open(os.path.join(base, name, "name")) as f:
                label = f.read()
            with open(os.path.join(base, name, "index")) as f:
                index = int(f.read().strip())
        except OSError:
            continue
        if "insta360" in label.lower() and index == 0:
            candidates.append("/dev/" + name)
    return candidates[0] if candidates else None


VCAM_LABEL = "Link2Cam"
VCAM_SETUP = (
    'sudo modprobe v4l2loopback devices=1 video_nr=10 card_label="Link2Cam" exclusive_caps=1'
)


def find_loopback():
    """Return the v4l2loopback device to send the virtual camera to, preferring one labelled Link2Cam."""
    base = "/sys/class/video4linux"
    found = []
    for name in sorted(os.listdir(base) if os.path.isdir(base) else []):
        node = os.path.join(base, name)
        try:
            with open(os.path.join(node, "name")) as f:
                label = f.read().strip()
        except OSError:
            continue
        driver = os.path.basename(os.path.realpath(os.path.join(node, "device", "driver")))
        if label == VCAM_LABEL:
            return "/dev/" + name
        if "loopback" in driver.lower() or "loopback" in label.lower():
            found.append("/dev/" + name)
    return found[0] if found else None


def v4l2(dev, *args):
    return subprocess.run(["v4l2-ctl", "-d", dev, *args], capture_output=True, text=True)


def list_controls(dev):
    """Parse `v4l2-ctl -L` into {name: {type, min, max, step, default, value, inactive, menu}}."""
    out = v4l2(dev, "-L").stdout
    ctrls, current = {}, None
    for line in out.splitlines():
        m = re.match(r"^\s*(\w+)\s+0x[0-9a-f]+\s+\((\w+)\)\s*:\s*(.*)$", line)
        if m:
            name, typ, rest = m.groups()
            info = {"type": typ, "inactive": "inactive" in rest, "menu": {}}
            for k, v in re.findall(r"(\w+)=(-?\w+)", rest):
                if k != "flags":
                    try:
                        info[k] = int(v)
                    except ValueError:
                        pass
            ctrls[name] = current = info
            continue
        m = re.match(r"^\s+(\d+):\s+(.+)$", line)
        if m and current is not None:
            current["menu"][int(m.group(1))] = m.group(2).strip()
    return ctrls


def list_mjpeg_modes(dev):
    """Return [(w, h, fps)] for MJPG, largest first."""
    out = v4l2(dev, "--list-formats-ext").stdout
    modes, fmt, size = [], None, None
    for line in out.splitlines():
        m = re.search(r"'(\w+)'", line)
        if "]: '" in line and m:
            fmt = m.group(1)
            continue
        m = re.search(r"Size: Discrete (\d+)x(\d+)", line)
        if m:
            size = (int(m.group(1)), int(m.group(2)))
            continue
        m = re.search(r"\(([\d.]+) fps\)", line)
        if m and fmt == "MJPG" and size:
            modes.append((size[0], size[1], round(float(m.group(1)))))
    modes = sorted(set(modes), key=lambda t: (t[0] * t[1], t[2]), reverse=True)
    return modes


class ControlWorker(threading.Thread):
    """Applies control changes off the UI thread, coalescing rapid updates (slider drags)."""

    def __init__(self, dev, on_error):
        super().__init__(daemon=True)
        self.dev, self.on_error = dev, on_error
        self.pending = {}
        self.cv = threading.Condition()

    def set(self, name, value):
        with self.cv:
            self.pending[name] = int(value)
            self.cv.notify()

    def run(self):
        while True:
            with self.cv:
                while not self.pending:
                    self.cv.wait()
                batch, self.pending = self.pending, {}
            arg = ",".join(f"{k}={v}" for k, v in batch.items())
            r = v4l2(self.dev, "-c", arg)
            if r.returncode != 0 and r.stderr.strip():
                GLib.idle_add(self.on_error, r.stderr.strip().splitlines()[-1])
            time.sleep(0.02)


# --------------------------------------------------------------------------- Insta360 vendor controls (UVC XU)
#
# Reverse-engineered, verified on a Link 2 (firmware with a 61-byte mode record):
#   unit 9, sel 2  : mode record; byte0 = mode (0 normal, 1 tracking, 6 DeskView), byte1 = 0 when writing
#   unit 9, sel 19 : tracking framing, 1 byte (1 head, 2 half body, 3 full body)
#   unit 9, sel 27 : feature switch, 2 bytes [feature, on]; 0x1C = AI zoom (write-only)
# Writes only take effect while the camera is streaming, and writes < ~50 ms apart can be dropped.

import ctypes  # noqa: E402
import fcntl  # noqa: E402
import queue  # noqa: E402
import struct  # noqa: E402

XU_UNIT = 9
SEL_MODE, SEL_FRAMING, SEL_FEATURE = 2, 19, 27
FEATURE_AI_ZOOM = 0x1C
MODE_NORMAL, MODE_TRACKING, MODE_DESKVIEW = 0, 1, 6
UVCIOC_CTRL_QUERY = 0xC0107521
UVC_SET_CUR, UVC_GET_CUR, UVC_GET_LEN = 0x01, 0x81, 0x85


class _XUQuery(ctypes.Structure):
    _fields_ = [("unit", ctypes.c_uint8), ("selector", ctypes.c_uint8), ("query", ctypes.c_uint8),
                ("size", ctypes.c_uint16), ("data", ctypes.c_void_p)]


class XU:
    def __init__(self, dev):
        self.fd = os.open(dev, os.O_RDWR | os.O_NONBLOCK)

    def _q(self, sel, query, buf):
        q = _XUQuery(XU_UNIT, sel, query, len(buf), ctypes.cast(buf, ctypes.c_void_p))
        fcntl.ioctl(self.fd, UVCIOC_CTRL_QUERY, q)

    def length(self, sel):
        b = ctypes.create_string_buffer(2)
        self._q(sel, UVC_GET_LEN, b)
        return struct.unpack("<H", b.raw)[0]

    def get(self, sel):
        b = ctypes.create_string_buffer(self.length(sel))
        self._q(sel, UVC_GET_CUR, b)
        return b.raw

    def set(self, sel, data):
        n = self.length(sel)
        self._q(sel, UVC_SET_CUR, ctypes.create_string_buffer(bytes(data).ljust(n, b"\0")[:n], n))

    def set_mode(self, mode):
        rec = bytearray(self.get(SEL_MODE))  # read-modify-write keeps the rest of the record intact
        rec[0], rec[1] = mode, 0
        self.set(SEL_MODE, rec)


class XUWorker(threading.Thread):
    """Serialises vendor-control writes with a gap between them."""

    def __init__(self, xu, on_error):
        super().__init__(daemon=True)
        self.xu, self.on_error, self.q = xu, on_error, queue.Queue()

    def submit(self, fn, label):
        self.q.put((fn, label))

    def run(self):
        while True:
            fn, label = self.q.get()
            try:
                fn(self.xu)
            except OSError as e:
                GLib.idle_add(self.on_error, f"{label} failed: {e.strerror}")
            time.sleep(0.12)


# --------------------------------------------------------------------------- config

def load_config():
    try:
        with open(CONFIG_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_config(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, CONFIG_FILE)


# --------------------------------------------------------------------------- UI helpers

def hold_button(icon, tooltip, on_step):
    """Button that fires once on press and repeats while held. on_step(held: bool)."""
    btn = Gtk.Button(icon_name=icon, tooltip_text=tooltip)
    btn.add_css_class("circular")
    btn.set_size_request(44, 44)
    timers = {"delay": 0, "repeat": 0}

    def stop(*_):
        for k in timers:
            if timers[k]:
                GLib.source_remove(timers[k])
                timers[k] = 0

    def repeat():
        on_step(True)
        return True

    def start_repeat():
        timers["delay"] = 0
        timers["repeat"] = GLib.timeout_add(70, repeat)
        return False

    def pressed(*_):
        stop()
        on_step(False)
        timers["delay"] = GLib.timeout_add(350, start_repeat)

    g = Gtk.GestureClick()
    g.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    g.connect("pressed", pressed)
    g.connect("released", stop)
    g.connect("cancel", stop)
    btn.add_controller(g)
    return btn


def scale_row(title, lo, hi, step, value, on_change, subtitle=None):
    row = Adw.ActionRow(title=title)
    if subtitle:
        row.set_subtitle(subtitle)
    adj = Gtk.Adjustment(lower=lo, upper=hi, step_increment=step, page_increment=step * 10, value=value)
    scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=adj, hexpand=True)
    scale.set_size_request(170, -1)
    scale.set_draw_value(True)
    scale.set_value_pos(Gtk.PositionType.LEFT)
    scale.set_digits(0)
    scale.set_valign(Gtk.Align.CENTER)
    adj.connect("value-changed", lambda a: on_change(int(round(a.get_value()))))
    row.add_suffix(scale)
    return row, adj, scale


# --------------------------------------------------------------------------- video recording

class Recorder:
    """Encodes camera JPEG frames plus the default microphone to an MP4 (H.264 + AAC).

    Runs in its own pipeline so it can be started and finalised without disturbing the preview.
    on_done(path, error) is called on the main loop once the file is closed; error is None on success.
    """
    ELEMENTS = {"x264enc": "gstreamer1.0-plugins-ugly", "avenc_aac": "gstreamer1.0-libav",
                "autoaudiosrc": "gstreamer1.0-plugins-good", "mp4mux": "gstreamer1.0-plugins-good"}

    @classmethod
    def missing_packages(cls):
        return sorted({pkg for el, pkg in cls.ELEMENTS.items() if not Gst.ElementFactory.find(el)})

    def __init__(self, path, mode, mirror, on_done, on_warning):
        w, h, fps = mode
        self.path, self.on_done, self.on_warning = path, on_done, on_warning
        self.started = time.monotonic()
        self.stopping = False
        self.timeout = 0
        kbps = w * h * fps // 5000  # ceiling only; quality mode normally stays well below it
        self.pipeline = Gst.parse_launch(
            "appsrc name=frames is-live=true do-timestamp=true format=time max-buffers=30 max-bytes=0 "
            f"leaky-type=downstream caps=image/jpeg,width={w},height={h},framerate={fps}/1 ! "
            f"jpegdec ! videoconvert n-threads=4 ! videoflip method={'horizontal-flip' if mirror else 'none'} ! "
            "video/x-raw,format=I420,colorimetry=bt709 ! queue ! "
            f"x264enc pass=qual quantizer=21 bitrate={kbps} speed-preset=veryfast tune=zerolatency "
            f"key-int-max={fps * 2} ! queue ! mux. "
            "autoaudiosrc name=mic ! queue max-size-time=3000000000 max-size-buffers=0 max-size-bytes=0 ! "
            "audioconvert ! audioresample ! audio/x-raw,rate=48000 ! avenc_aac bitrate=160000 ! queue ! mux. "
            "mp4mux name=mux ! filesink name=file")
        self.pipeline.get_by_name("file").set_property("location", path)
        self.src = self.pipeline.get_by_name("frames")
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message::eos", lambda *_: self._finish(None))
        bus.connect("message::error", lambda _b, m: self._finish(m.parse_error()[0].message))
        bus.connect("message::warning", self._on_warning)
        self.pipeline.set_state(Gst.State.PLAYING)

    def push(self, sample):
        """Called from the preview's streaming thread."""
        if self.stopping:
            return
        buf = sample.get_buffer().copy_deep()  # don't hold on to the camera's own buffers
        buf.pts = buf.dts = Gst.CLOCK_TIME_NONE  # let appsrc stamp it with this pipeline's clock
        self.src.emit("push-buffer", buf)

    def _on_warning(self, _bus, msg):
        # autoaudiosrc falls back to silence when there is no usable microphone.
        if msg.src and msg.src.get_name() == "mic":
            self.on_warning("No microphone found — recording without sound")

    def stop(self):
        if not self.stopping:
            self.stopping = True
            self.pipeline.send_event(Gst.Event.new_eos())
            self.timeout = GLib.timeout_add_seconds(10, self._finish, "Timed out while closing the file")

    def stop_and_wait(self):
        """Blocking stop for application exit, so the MP4 index still gets written."""
        self.stop()
        if self.pipeline:
            msg = self.pipeline.get_bus().timed_pop_filtered(
                10 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
            ok = msg and msg.type == Gst.MessageType.EOS
            self._finish(None if ok else "Could not close the file")

    def _finish(self, error):
        if self.pipeline:
            self.stopping = True
            if self.timeout:
                GLib.source_remove(self.timeout)
                self.timeout = 0
            self.pipeline.get_bus().remove_signal_watch()
            self.pipeline.set_state(Gst.State.NULL)
            self.pipeline = None
            self.on_done(self.path, error)
        return False


# --------------------------------------------------------------------------- main window

class Link2Window(Adw.ApplicationWindow):
    def __init__(self, app, dev):
        super().__init__(application=app, title="Link2Cam")
        self.set_default_size(1280, 760)
        self.dev = dev
        self.cfg = load_config()
        self.pipeline = None
        self.snap_sink = None
        self.recorder = None
        self.flip = None
        self.ctrls = list_controls(dev)
        self.modes = list_mjpeg_modes(dev) or [(1920, 1080, 30)]
        self.worker = ControlWorker(dev, self.toast)
        self.worker.start()
        self.adjs = {}
        self._syncing = False
        self.xu = self.xu_worker = None
        try:
            self.xu = XU(dev)
            self.xu.length(SEL_MODE)
            self.xu_worker = XUWorker(self.xu, self.toast)
            self.xu_worker.start()
        except OSError:
            self.xu = None

        # pan/tilt readback on this camera is unreliable, so we keep our own state.
        self.pan = self._sane("pan_absolute")
        self.tilt = self._sane("tilt_absolute")
        self.zoom = self.ctrls.get("zoom_absolute", {}).get("value", 100)

        self.toasts = Adw.ToastOverlay()
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(self._build_header())
        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, shrink_end_child=False, resize_end_child=False)
        paned.set_start_child(self._build_preview())
        self.sidebar = self._build_sidebar()
        self.sidebar.set_visible(self.panel_btn.get_active())
        paned.set_end_child(self.sidebar)
        paned.set_position(860)
        toolbar.set_content(paned)
        self.toasts.set_child(toolbar)
        self.set_content(self.toasts)

        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)

        self.connect("close-request", self._on_close)
        self.start_pipeline()

    # ---------------- state helpers
    def _sane(self, name):
        c = self.ctrls.get(name)
        if not c:
            return 0
        v = c.get("value", 0)
        return v if c.get("min", 0) <= v <= c.get("max", 0) else 0

    def has(self, name):
        return name in self.ctrls

    def toast(self, msg):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(msg), timeout=3))
        return False

    def set_ctrl(self, name, value):
        if self.has(name):
            self.worker.set(name, value)

    # ---------------- header
    def _build_header(self):
        header = Adw.HeaderBar()

        self.mode_model = Gtk.StringList()
        for w, h, fps in self.modes:
            self.mode_model.append(f"{w}×{h} @ {fps} fps")
        self.mode_drop = Gtk.DropDown(model=self.mode_model, tooltip_text="Resolution / frame rate")
        want = tuple(self.cfg.get("mode", (1920, 1080, 30)))
        idx = self.modes.index(want) if want in self.modes else 0
        self.mode_drop.set_selected(idx)
        self.mode_drop.connect("notify::selected", lambda *_: self.start_pipeline())
        header.pack_start(self.mode_drop)

        # These stay in the header so they are reachable with the settings panel hidden.
        self.panel_btn = Gtk.ToggleButton(icon_name="sidebar-show-right-symbolic",
                                          tooltip_text="Show settings panel (F9)",
                                          active=self.cfg.get("panel", True))
        self.panel_btn.connect("toggled", self._on_panel)
        header.pack_end(self.panel_btn)

        rec_box = Gtk.Box(spacing=6)
        self.rec_icon = Gtk.Image(icon_name="media-record-symbolic")
        self.rec_time = Gtk.Label(visible=False, css_classes=["numeric"])
        rec_box.append(self.rec_icon)
        rec_box.append(self.rec_time)
        self.rec_btn = Gtk.Button(child=rec_box, tooltip_text="Record video (R)")
        self.rec_btn.connect("clicked", lambda *_: self.toggle_recording())
        header.pack_end(self.rec_btn)

        snap = Gtk.Button(icon_name="camera-photo-symbolic", tooltip_text="Take snapshot (S)")
        snap.add_css_class("suggested-action")
        snap.connect("clicked", lambda *_: self.snapshot())
        header.pack_end(snap)

        mirror = Gtk.ToggleButton(icon_name="object-flip-horizontal-symbolic", tooltip_text="Mirror preview (M)")
        mirror.set_active(self.cfg.get("mirror", True))
        mirror.connect("toggled", self._on_mirror)
        self.mirror_btn = mirror
        header.pack_end(mirror)

        folder = Gtk.Button(icon_name="folder-pictures-symbolic", tooltip_text="Open photos and videos folder")
        folder.connect("clicked", self._open_snaps)
        header.pack_end(folder)
        return header

    def _on_panel(self, btn):
        self._set_cfg("panel", btn.get_active())
        self.sidebar.set_visible(btn.get_active())

    # ---------------- preview
    def _build_preview(self):
        self.picture = Gtk.Picture(hexpand=True, vexpand=True)
        self.picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        frame = Gtk.Box()
        frame.add_css_class("view")
        frame.append(self.picture)
        self.status = Adw.StatusPage(icon_name="camera-disabled-symbolic", visible=False, vexpand=True, hexpand=True)
        overlay = Gtk.Overlay(child=frame)
        overlay.add_overlay(self.status)
        overlay.set_size_request(480, 270)
        return overlay

    def start_pipeline(self):
        self.stop_pipeline()
        w, h, fps = self.modes[self.mode_drop.get_selected()]
        self.cfg["mode"] = [w, h, fps]
        save_config(self.cfg)
        desc = (
            f"v4l2src device={self.dev} ! image/jpeg,width={w},height={h},framerate={fps}/1 ! tee name=t "
            "t. ! queue max-size-buffers=4 leaky=downstream ! appsink name=snap drop=true max-buffers=1 sync=false "
            "t. ! queue max-size-buffers=2 leaky=downstream ! jpegdec ! tee name=raw "
            "raw. ! queue max-size-buffers=2 leaky=downstream ! videoconvert ! "
            "videoflip name=flip ! gtk4paintablesink name=view sync=false "
        )
        self.vcam_dev = find_loopback() if self.cfg.get("vcam", False) else None
        if self.cfg.get("vcam", False) and not self.vcam_dev:
            self.toast("Virtual camera device not found — see Output section")
        if self.vcam_dev:
            # Keep the virtual camera at most 1080 tall so 4K modes don't swamp the loopback device.
            vw, vh = (w, h) if h <= 1080 else (w * 1080 // h, 1080)
            desc += (
                "raw. ! queue max-size-buffers=2 leaky=downstream ! videoconvert ! videoscale ! "
                f"video/x-raw,width={vw},height={vh} ! videoflip name=vflip ! videoconvert ! "
                f"video/x-raw,format=YUY2 ! v4l2sink name=vcam device={self.vcam_dev} sync=false"
            )
        try:
            self.pipeline = Gst.parse_launch(desc)
        except GLib.Error as e:
            self._show_error("Could not build video pipeline", e.message)
            return
        self.flip = self.pipeline.get_by_name("flip")
        self.vflip = self.pipeline.get_by_name("vflip")
        self.snap_sink = self.pipeline.get_by_name("snap")
        self.snap_sink.connect("new-sample", self._on_sample)
        self._apply_mirror()
        self._update_vcam_status()
        self.picture.set_paintable(self.pipeline.get_by_name("view").props.paintable)
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", self._on_bus_error)
        self.status.set_visible(False)
        self.pipeline.set_state(Gst.State.PLAYING)

    def stop_pipeline(self):
        self.stop_recording()
        if self.pipeline:
            self.pipeline.get_bus().remove_signal_watch()
            self.pipeline.set_state(Gst.State.NULL)
            self.pipeline = None

    def _on_bus_error(self, _bus, msg):
        err, dbg = msg.parse_error()
        if msg.src and msg.src.get_name() == "vcam":
            # Don't lose the preview because the loopback device misbehaved.
            self.cfg["vcam"] = False
            save_config(self.cfg)
            if hasattr(self, "vcam_switch"):
                self.vcam_switch.set_active(False)
            self.toast(f"Virtual camera stopped: {err.message}")
            GLib.idle_add(self.start_pipeline)
            return
        busy = "busy" in (err.message + (dbg or "")).lower()
        self.stop_pipeline()
        self._show_error(
            "Camera is busy" if busy else "Video error",
            "Another app (browser, Zoom, OBS…) is using the camera. Close it and reselect a resolution to retry."
            if busy else err.message,
        )

    def _show_error(self, title, desc):
        self.status.set_title(title)
        self.status.set_description(GLib.markup_escape_text(desc))
        self.status.set_visible(True)

    def _on_mirror(self, btn):
        self.cfg["mirror"] = btn.get_active()
        save_config(self.cfg)
        self._apply_mirror()

    def _apply_mirror(self):
        if self.flip:
            self.flip.set_property("method", "horizontal-flip" if self.cfg.get("mirror", True) else "none")
        if getattr(self, "vflip", None):
            self.vflip.set_property("method", "horizontal-flip" if self.cfg.get("vcam_mirror", True) else "none")

    def snapshot(self):
        if not self.snap_sink:
            return
        sample = self.snap_sink.get_property("last-sample")
        if not sample:
            self.toast("No frame yet")
            return
        buf = sample.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return
        try:
            data = bytes(info.data)
        finally:
            buf.unmap(info)
        os.makedirs(SNAP_DIR, exist_ok=True)
        path = os.path.join(SNAP_DIR, time.strftime("link2-%Y%m%d-%H%M%S.jpg"))
        if self.cfg.get("snap_mirror", False):
            # Decode, flip, re-encode. The untouched camera JPEG is written otherwise (no quality loss).
            loader = GdkPixbuf.PixbufLoader.new_with_type("jpeg")
            loader.write(data)
            loader.close()
            loader.get_pixbuf().flip(True).savev(path, "jpeg", ["quality"], ["95"])
        else:
            with open(path, "wb") as f:
                f.write(data)
        self.toast(f"Saved {os.path.basename(path)}")

    # ---------------- recording
    def toggle_recording(self):
        if self.recorder:
            self.stop_recording()
        else:
            self.start_recording()

    def start_recording(self):
        if not self.pipeline or not self.snap_sink.get_property("last-sample"):
            self.toast("No frame yet")
            return
        missing = Recorder.missing_packages()
        if missing:
            self.toast("Recording needs: sudo apt install " + " ".join(missing))
            return
        os.makedirs(SNAP_DIR, exist_ok=True)
        path = os.path.join(SNAP_DIR, time.strftime("link2-%Y%m%d-%H%M%S.mp4"))
        try:
            self.recorder = Recorder(path, self.cfg["mode"], self.cfg.get("snap_mirror", False),
                                     self._on_recorded, self.toast)
        except GLib.Error as e:
            self.toast(f"Could not start recording: {e.message}")
            return
        self.snap_sink.set_property("emit-signals", True)
        self._set_recording_ui(True)
        self._tick_recording()
        self.rec_timer = GLib.timeout_add(500, self._tick_recording)

    def stop_recording(self):
        if self.recorder and not self.recorder.stopping:
            self.snap_sink.set_property("emit-signals", False)
            self.rec_btn.set_sensitive(False)  # until the file is closed
            self.recorder.stop()

    def _on_sample(self, sink):
        sample = sink.emit("pull-sample")
        rec = self.recorder
        if sample and rec:
            rec.push(sample)
        return Gst.FlowReturn.OK

    def _tick_recording(self):
        if self.recorder and not self.recorder.stopping:
            m, s = divmod(int(time.monotonic() - self.recorder.started), 60)
            self.rec_time.set_label(f"{m}:{s:02d}")
        return True

    def _set_recording_ui(self, on):
        # Changing either of these restarts the camera stream, which would cut the recording short.
        self.mode_drop.set_sensitive(not on)
        self.vcam_switch.set_sensitive(not on)
        self.rec_btn.set_sensitive(True)
        self.rec_icon.set_from_icon_name("media-playback-stop-symbolic" if on else "media-record-symbolic")
        self.rec_time.set_visible(on)
        self.rec_btn.set_tooltip_text("Stop recording (R)" if on else "Record video (R)")
        (self.rec_btn.add_css_class if on else self.rec_btn.remove_css_class)("destructive-action")

    def _on_recorded(self, path, error):
        self.recorder = None
        self.snap_sink.set_property("emit-signals", False)
        GLib.source_remove(self.rec_timer)
        self._set_recording_ui(False)
        self.toast(f"Recording failed: {error}" if error else f"Saved {os.path.basename(path)}")

    def _open_snaps(self, *_):
        os.makedirs(SNAP_DIR, exist_ok=True)
        Gio.AppInfo.launch_default_for_uri(GLib.filename_to_uri(SNAP_DIR), None)

    # ---------------- sidebar
    def _build_sidebar(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                      margin_top=12, margin_bottom=18, margin_start=12, margin_end=12)
        if self.xu:
            box.append(self._build_ai())
        box.append(self._build_ptz())
        box.append(self._build_presets())
        if self.has("focus_automatic_continuous") or self.has("focus_absolute"):
            box.append(self._build_focus())
        box.append(self._build_image())
        box.append(self._build_output())
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, child=box)
        scroll.set_size_request(380, -1)
        return scroll

    # ---------------- AI modes (vendor controls)
    def _toggle_strip(self, items, on_pick):
        """Linked row of toggle buttons; items = [(value, label, tooltip)]. Returns {value: button}."""
        strip = Gtk.Box(css_classes=["linked"], homogeneous=True, hexpand=True,
                        margin_top=8, margin_bottom=8, margin_start=12, margin_end=12)
        btns, first = {}, None
        for value, label, tip in items:
            b = Gtk.ToggleButton(label=label, tooltip_text=tip)
            if first:
                b.set_group(first)
            else:
                first = b
            b.connect("toggled", lambda btn, v=value: btn.get_active() and not self._syncing and on_pick(v))
            strip.append(b)
            btns[value] = b
        return strip, btns

    def _build_ai(self):
        group = Adw.PreferencesGroup(title="AI camera",
                                     description="Tracking follows you; DeskView points at your desk (T toggles tracking).")
        strip, self.mode_btns = self._toggle_strip(
            [(MODE_NORMAL, "Off", "Normal camera, manual control"),
             (MODE_TRACKING, "Track", "AI tracking follows you"),
             (MODE_DESKVIEW, "DeskView", "Shows your desk (picture is turned for a downward view)")],
            self.set_ai_mode)
        group.add(Adw.PreferencesRow(activatable=False, child=strip))

        lbl = Gtk.Label(label="Tracking framing", xalign=0, css_classes=["caption", "dim-label"], margin_start=12,
                        margin_top=6)
        fstrip, self.framing_btns = self._toggle_strip(
            [(1, "Head", "Close-up"), (2, "Half body", "Head and shoulders"), (3, "Full body", "Wide")],
            self.set_framing)
        fbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        fbox.append(lbl)
        fbox.append(fstrip)
        group.add(Adw.PreferencesRow(activatable=False, child=fbox))

        self.aizoom = Adw.SwitchRow(title="AI zoom", subtitle="Zoom to the framing while tracking (experimental)",
                                    active=self.cfg.get("ai_zoom", False))
        self.aizoom.connect("notify::active", self._on_aizoom)
        group.add(self.aizoom)

        # Reflect the camera's current state.
        try:
            mode = self.xu.get(SEL_MODE)[0]
            framing = self.xu.get(SEL_FRAMING)[0]
        except OSError:
            mode, framing = MODE_NORMAL, 2
        self.ai_mode = mode if mode in self.mode_btns else MODE_NORMAL
        self._sync_toggles(self.mode_btns, self.ai_mode)
        self._sync_toggles(self.framing_btns, framing if framing in self.framing_btns else 2)
        return group

    def _sync_toggles(self, btns, value):
        self._syncing = True
        btns[value].set_active(True)
        self._syncing = False

    def set_ai_mode(self, mode, quiet=False):
        if not self.xu_worker:
            return
        self.ai_mode = mode
        self._sync_toggles(self.mode_btns, mode)
        self.xu_worker.submit(lambda x: x.set_mode(mode), "Mode change")
        if mode == MODE_TRACKING and self.cfg.get("ai_zoom", False):
            self.xu_worker.submit(lambda x: x.set(SEL_FEATURE, bytes([FEATURE_AI_ZOOM, 1])), "AI zoom")
        if not quiet:
            self.toast({MODE_NORMAL: "Tracking off", MODE_TRACKING: "Tracking on",
                        MODE_DESKVIEW: "DeskView on"}[mode])

    def set_framing(self, value):
        if self.xu_worker:
            self.xu_worker.submit(lambda x: x.set(SEL_FRAMING, bytes([value])), "Framing")

    def _on_aizoom(self, sw, _p):
        self._set_cfg("ai_zoom", sw.get_active())
        if self.xu_worker:
            on = int(sw.get_active())
            self.xu_worker.submit(lambda x: x.set(SEL_FEATURE, bytes([FEATURE_AI_ZOOM, on])), "AI zoom")

    def _manual_takeover(self):
        """Manual pan/tilt would fight the tracker, so switch AI modes off first."""
        if self.xu_worker and getattr(self, "ai_mode", MODE_NORMAL) != MODE_NORMAL:
            self.set_ai_mode(MODE_NORMAL, quiet=True)
            self.toast("Switched to manual control")

    def _build_ptz(self):
        group = Adw.PreferencesGroup(title="Pan · Tilt · Zoom",
                                     description="Click to step, hold to move. Arrow keys, +/−, Home.")
        pad = Gtk.Grid(row_spacing=6, column_spacing=6, halign=Gtk.Align.CENTER, margin_top=6, margin_bottom=6)
        pad.attach(hold_button("go-up-symbolic", "Tilt up", lambda h: self.nudge(0, 1, h)), 1, 0, 1, 1)
        pad.attach(hold_button("go-previous-symbolic", "Pan left", lambda h: self.nudge(-1, 0, h)), 0, 1, 1, 1)
        home = Gtk.Button(icon_name="find-location-symbolic", tooltip_text="Center (Home)")
        home.add_css_class("circular")
        home.set_size_request(44, 44)
        home.connect("clicked", lambda *_: self.center())
        pad.attach(home, 1, 1, 1, 1)
        pad.attach(hold_button("go-next-symbolic", "Pan right", lambda h: self.nudge(1, 0, h)), 2, 1, 1, 1)
        pad.attach(hold_button("go-down-symbolic", "Tilt down", lambda h: self.nudge(0, -1, h)), 1, 2, 1, 1)

        step_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, valign=Gtk.Align.CENTER, margin_start=18)
        step_box.append(Gtk.Label(label="Step", css_classes=["dim-label", "caption"]))
        self.step_deg = self.cfg.get("step", 5)
        first = None
        for deg in (1, 5, 15):
            b = Gtk.ToggleButton(label=f"{deg}°")
            if first:
                b.set_group(first)
            else:
                first = b
            b.set_active(deg == self.step_deg)
            b.connect("toggled", self._on_step, deg)
            step_box.append(b)
        pad.attach(step_box, 3, 0, 1, 3)

        pad_row = Adw.PreferencesRow(activatable=False, child=pad)
        group.add(pad_row)

        if self.has("zoom_absolute"):
            z = self.ctrls["zoom_absolute"]
            row, self.zoom_adj, _ = scale_row("Zoom", z["min"], z["max"], 1, self.zoom, self._on_zoom)
            group.add(row)
            zbox = Gtk.Box(spacing=6, homogeneous=True, margin_top=6, margin_bottom=6, margin_start=12, margin_end=12)
            for mult in (1, 1.5, 2, 3, 4):
                val = int(z["min"] * mult)
                if val <= z["max"]:
                    b = Gtk.Button(label=f"{mult:g}×")
                    b.connect("clicked", lambda _b, v=val: self.zoom_adj.set_value(v))
                    zbox.append(b)
            group.add(Adw.PreferencesRow(activatable=False, child=zbox))
        return group

    def _on_step(self, btn, deg):
        if btn.get_active():
            self.step_deg = deg
            self.cfg["step"] = deg
            save_config(self.cfg)

    def _clamp(self, name, v):
        c = self.ctrls.get(name, {})
        return max(c.get("min", v), min(c.get("max", v), v))

    def nudge(self, dx, dy, held=False):
        step = DEG if held else self.step_deg * DEG
        if self.cfg.get("mirror", True):
            dx = -dx  # make "left" match what you see in a mirrored preview
        self.move_to(self.pan + dx * step, self.tilt + dy * step)

    def move_to(self, pan, tilt):
        self._manual_takeover()
        self.pan = self._clamp("pan_absolute", pan)
        self.tilt = self._clamp("tilt_absolute", tilt)
        self.set_ctrl("pan_absolute", self.pan)
        self.set_ctrl("tilt_absolute", self.tilt)

    def center(self):
        self.move_to(0, 0)

    def _on_zoom(self, v):
        self.zoom = v
        self.set_ctrl("zoom_absolute", v)

    def _build_presets(self):
        group = Adw.PreferencesGroup(title="Position presets",
                                     description="Click to recall (keys 1–4). Use the pin to store the current view.")
        self.presets = self.cfg.setdefault("presets", {})
        grid = Gtk.Grid(row_spacing=6, column_spacing=6, column_homogeneous=True,
                        margin_top=6, margin_bottom=6, margin_start=12, margin_end=12)
        self.preset_btns = {}
        for i in range(1, NUM_PRESETS + 1):
            cell = Gtk.Box(css_classes=["linked"], hexpand=True)
            recall = Gtk.Button(label=str(i), hexpand=True)
            recall.connect("clicked", lambda _b, n=i: self.recall_preset(n))
            save = Gtk.Button(icon_name="view-pin-symbolic", tooltip_text=f"Save current view as preset {i}")
            save.connect("clicked", lambda _b, n=i: self.save_preset(n))
            cell.append(recall)
            cell.append(save)
            self.preset_btns[i] = recall
            grid.attach(cell, (i - 1) % 2, (i - 1) // 2, 1, 1)
        self._refresh_presets()
        group.add(Adw.PreferencesRow(activatable=False, child=grid))
        return group

    def _refresh_presets(self):
        for i, b in self.preset_btns.items():
            p = self.presets.get(str(i))
            b.set_sensitive(p is not None)
            if p:
                b.set_tooltip_text(f"Pan {p['pan'] / DEG:+.0f}°  Tilt {p['tilt'] / DEG:+.0f}°  Zoom {p['zoom'] / 100:.1f}×")
            else:
                b.set_tooltip_text("Empty")

    def save_preset(self, n):
        self.presets[str(n)] = {"pan": self.pan, "tilt": self.tilt, "zoom": self.zoom}
        save_config(self.cfg)
        self._refresh_presets()
        self.toast(f"Preset {n} saved")

    def recall_preset(self, n):
        p = self.presets.get(str(n))
        if not p:
            return
        self.move_to(p["pan"], p["tilt"])
        if hasattr(self, "zoom_adj"):
            self.zoom_adj.set_value(p["zoom"])

    def _build_focus(self):
        group = Adw.PreferencesGroup(title="Focus")
        if self.has("focus_automatic_continuous"):
            af = Adw.SwitchRow(title="Autofocus", active=bool(self.ctrls["focus_automatic_continuous"]["value"]))
            group.add(af)
        if self.has("focus_absolute"):
            c = self.ctrls["focus_absolute"]
            row, adj, _ = scale_row("Manual focus", c["min"], c["max"], 1, c["value"],
                                    lambda v: self.set_ctrl("focus_absolute", v))
            group.add(row)
            self.adjs["focus_absolute"] = adj
        if self.has("focus_automatic_continuous") and self.has("focus_absolute"):
            row.set_sensitive(not af.get_active())

            def af_changed(sw, _p):
                self.set_ctrl("focus_automatic_continuous", int(sw.get_active()))
                row.set_sensitive(not sw.get_active())
                if not sw.get_active():
                    self.set_ctrl("focus_absolute", int(adj.get_value()))
            af.connect("notify::active", af_changed)
        elif self.has("focus_automatic_continuous"):
            af.connect("notify::active", lambda sw, _p: self.set_ctrl("focus_automatic_continuous", int(sw.get_active())))
        return group

    def _build_image(self):
        group = Adw.PreferencesGroup(title="Image")
        reset = Gtk.Button(label="Reset", valign=Gtk.Align.CENTER, tooltip_text="Restore camera defaults")
        reset.add_css_class("flat")
        reset.connect("clicked", self._reset_image)
        group.set_header_suffix(reset)

        for name, title in (("brightness", "Brightness"), ("contrast", "Contrast"),
                            ("saturation", "Saturation"), ("sharpness", "Sharpness"), ("hue", "Hue")):
            if self.has(name):
                c = self.ctrls[name]
                row, adj, _ = scale_row(title, c["min"], c["max"], c.get("step", 1), c["value"],
                                        lambda v, n=name: self.set_ctrl(n, v))
                group.add(row)
                self.adjs[name] = adj

        if self.has("white_balance_automatic"):
            self.awb = Adw.SwitchRow(title="Auto white balance",
                                     active=bool(self.ctrls["white_balance_automatic"]["value"]))
            group.add(self.awb)
            if self.has("white_balance_temperature"):
                c = self.ctrls["white_balance_temperature"]
                wb_row, adj, _ = scale_row("Color temperature", c["min"], c["max"], 50, c["value"],
                                           lambda v: self.set_ctrl("white_balance_temperature", v), subtitle="Kelvin")
                wb_row.set_sensitive(not self.awb.get_active())
                group.add(wb_row)
                self.adjs["white_balance_temperature"] = adj

                def awb_changed(sw, _p):
                    self.set_ctrl("white_balance_automatic", int(sw.get_active()))
                    wb_row.set_sensitive(not sw.get_active())
                    if not sw.get_active():
                        self.set_ctrl("white_balance_temperature", int(adj.get_value()))
                self.awb.connect("notify::active", awb_changed)

        if self.has("power_line_frequency") and self.ctrls["power_line_frequency"]["menu"]:
            c = self.ctrls["power_line_frequency"]
            keys = sorted(c["menu"])
            row = Adw.ComboRow(title="Anti-flicker", model=Gtk.StringList.new([c["menu"][k] for k in keys]))
            if c.get("value") in keys:
                row.set_selected(keys.index(c["value"]))
            row.connect("notify::selected", lambda r, _p: self.set_ctrl("power_line_frequency", keys[r.get_selected()]))
            group.add(row)
        return group

    def _build_output(self):
        group = Adw.PreferencesGroup(title="Output")

        snap = Adw.SwitchRow(title="Mirror photos and videos", subtitle="Save them flipped, like the preview",
                             active=self.cfg.get("snap_mirror", False))
        snap.connect("notify::active", lambda sw, _p: self._set_cfg("snap_mirror", sw.get_active()))
        group.add(snap)

        self.vcam_switch = Adw.SwitchRow(title="Virtual camera",
                                         active=self.cfg.get("vcam", False))
        self.vcam_switch.connect("notify::active", self._on_vcam)
        group.add(self.vcam_switch)

        self.vcam_mirror_row = Adw.SwitchRow(title="Mirror virtual camera",
                                             subtitle="What Zoom / Meet / OBS receive",
                                             active=self.cfg.get("vcam_mirror", True))
        self.vcam_mirror_row.connect("notify::active", self._on_vcam_mirror)
        group.add(self.vcam_mirror_row)

        self.vcam_help = Adw.ActionRow(title="Setup needed",
                                       subtitle="Run this once in a terminal, then toggle Virtual camera:")
        copy = Gtk.Button(icon_name="edit-copy-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Copy command")
        copy.add_css_class("flat")
        copy.connect("clicked", self._copy_setup)
        self.vcam_help.add_suffix(copy)
        group.add(self.vcam_help)
        self._update_vcam_status()
        return group

    def _set_cfg(self, key, value):
        self.cfg[key] = value
        save_config(self.cfg)

    def _on_vcam(self, sw, _p):
        if sw.get_active() == self.cfg.get("vcam", False):
            return
        self._set_cfg("vcam", sw.get_active())
        if sw.get_active() and not find_loopback():
            self.toast("No v4l2loopback device — run the setup command below")
            self._set_cfg("vcam", False)
            sw.set_active(False)
            self._update_vcam_status()
            return
        self.start_pipeline()

    def _on_vcam_mirror(self, sw, _p):
        self._set_cfg("vcam_mirror", sw.get_active())
        self._apply_mirror()

    def _update_vcam_status(self):
        if not hasattr(self, "vcam_switch"):
            return
        dev = find_loopback()
        active = bool(getattr(self, "vcam_dev", None))
        if active:
            self.vcam_switch.set_subtitle(f"Sending to {self.vcam_dev} — choose “{VCAM_LABEL}” in other apps")
        elif dev:
            self.vcam_switch.set_subtitle(f"Off · device ready at {dev}")
        else:
            self.vcam_switch.set_subtitle("Off · loopback driver not loaded")
        self.vcam_help.set_visible(dev is None)
        self.vcam_mirror_row.set_sensitive(active)

    def _copy_setup(self, *_):
        self.get_clipboard().set(VCAM_SETUP)
        self.toast("Command copied")

    def _reset_image(self, *_):
        for name in ("brightness", "contrast", "saturation", "sharpness", "hue", "white_balance_temperature"):
            if name in self.adjs and "default" in self.ctrls[name]:
                self.adjs[name].set_value(self.ctrls[name]["default"])
        if hasattr(self, "awb"):
            self.awb.set_active(True)
        self.toast("Image settings reset")

    # ---------------- keyboard
    def _on_key(self, _ctl, keyval, _code, state):
        from gi.repository import Gdk
        if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK):
            return False
        k = Gdk.keyval_name(keyval) or ""
        moves = {"Left": (-1, 0), "Right": (1, 0), "Up": (0, 1), "Down": (0, -1)}
        if k in moves:
            self.nudge(*moves[k])
        elif k in ("plus", "equal", "KP_Add") and hasattr(self, "zoom_adj"):
            self.zoom_adj.set_value(self.zoom + 10)
        elif k in ("minus", "KP_Subtract") and hasattr(self, "zoom_adj"):
            self.zoom_adj.set_value(self.zoom - 10)
        elif k == "Home":
            self.center()
        elif k in ("s", "S"):
            self.snapshot()
        elif k in ("r", "R"):
            self.toggle_recording()
        elif k == "F9":
            self.panel_btn.set_active(not self.panel_btn.get_active())
        elif k in ("t", "T") and self.xu_worker:
            self.set_ai_mode(MODE_NORMAL if self.ai_mode == MODE_TRACKING else MODE_TRACKING)
        elif k in ("m", "M"):
            self.mirror_btn.set_active(not self.mirror_btn.get_active())
        elif k in [str(i) for i in range(1, NUM_PRESETS + 1)]:
            self.recall_preset(int(k))
        else:
            return False
        return True

    def _on_close(self, *_):
        if self.recorder:
            self.recorder.stop_and_wait()
        self.stop_pipeline()
        return False


class Link2App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)

    def do_activate(self):
        win = self.get_active_window()
        if win:
            win.present()
            return
        dev = find_device()
        if not dev:
            dlg = Adw.ApplicationWindow(application=self, title="Link2Cam")
            dlg.set_default_size(480, 320)
            dlg.set_content(Adw.StatusPage(icon_name="camera-disabled-symbolic", title="Insta360 Link 2 not found",
                                           description="Plug the camera in, or set LINK2_DEVICE=/dev/videoN."))
            dlg.present()
            return
        Link2Window(self, dev).present()


def main():
    if subprocess.run(["which", "v4l2-ctl"], capture_output=True).returncode != 0:
        print("v4l2-ctl not found: sudo apt install v4l-utils", file=sys.stderr)
        return 1
    Gst.init(None)
    return Link2App().run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
