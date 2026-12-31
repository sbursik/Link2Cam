# Link2Cam

A small Linux desktop app to preview and control the **Insta360 Link 2** webcam, with buttons for the features Insta360's own software doesn't offer on Linux.

Built with Python, GTK4/libadwaita and GStreamer. Camera controls go through standard V4L2 plus the camera's vendor UVC extension unit. No kernel module, daemon or root access is needed, except for the optional virtual camera.

## Features

- **Live preview.** MJPEG at up to 4K30, or 1080p/1440p at 60 fps, with a mirror toggle.
- **AI camera:**
  - **Track**: AI tracking follows you.
  - **DeskView**: points at your desk.
  - **Off**: manual control.
  - Tracking framing: Head, Half body or Full body, plus an experimental AI zoom switch.
  - Manual pan/tilt automatically switches tracking off, so the camera isn't fighting you.
- **Pan / tilt / zoom.** Click to step (1°, 5° or 15°), hold to move smoothly, and one-click centering. Zoom has a slider and 1×–4× buttons.
- **Position presets.** Four slots that save and recall pan, tilt and zoom.
- **Focus and image.** Autofocus, manual focus, brightness, contrast, saturation, sharpness, hue, white balance and anti-flicker, with a Reset button.
- **Snapshots.** Saves full-resolution JPEGs to `~/Pictures/Link2`, optionally mirrored.
- **Video recording.** Records MP4 (H.264, with sound from your default microphone) at the current resolution, to the same folder as snapshots. The resolution and virtual camera switch are locked while recording.
- **Hideable settings panel.** Hide the whole panel for a clean preview; photo, video, mirror and resolution controls stay in the header bar.
- **Virtual camera.** Re-publishes the (optionally mirrored) picture as a `Link2Cam` webcam for Zoom, Meet, OBS or a browser. This also lets the app and a video call use the camera at the same time.

### Keyboard shortcuts

| Key | Action |
|---|---|
| Arrow keys | Pan / tilt |
| `+` / `−` | Zoom |
| `Home` | Center |
| `1`–`4` | Recall preset |
| `T` | Toggle tracking |
| `S` | Snapshot |
| `R` | Start / stop recording |
| `F9` | Show / hide settings panel |
| `M` | Mirror preview |

## Requirements

Tested on Ubuntu with kernel 7.0 and Python 3.14. Any recent distro with GTK4 and libadwaita should work.

```bash
sudo apt install v4l-utils python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 \
    gir1.2-gstreamer-1.0 gstreamer1.0-plugins-good gstreamer1.0-gtk4

# for video recording
sudo apt install gstreamer1.0-plugins-ugly gstreamer1.0-libav
```

## Install and run

```bash
git clone https://github.com/sbursik/Link2Cam.git
cd Link2Cam
./install.sh        # adds Link2Cam to your app menu (optional)
python3 link2cam.py # or run it directly
```

If you have more than one camera and the Link 2 isn't detected automatically, set `LINK2_DEVICE=/dev/videoN`.

### Virtual camera (optional)

Load the loopback driver once per boot:

```bash
sudo modprobe v4l2loopback devices=1 video_nr=10 card_label="Link2Cam" exclusive_caps=1
```

To load it automatically at every boot:

```bash
echo v4l2loopback | sudo tee /etc/modules-load.d/link2cam.conf
echo 'options v4l2loopback devices=1 video_nr=10 card_label="Link2Cam" exclusive_caps=1' | sudo tee /etc/modprobe.d/link2cam.conf
```

Then switch on **Virtual camera** in the app's Output section and choose **Link2Cam** as the camera in your video-call app. Keep Link2Cam open while the call is running.

## Notes and limitations

- Vendor (AI) controls only take effect while the camera is streaming. Link2Cam is always streaming while it is open.
- The camera reports meaningless pan/tilt values until something has moved it, so Link2Cam tracks the position itself.
- **Not included on purpose:**
  - Gesture on/off: reportedly, switching gestures off can erase the camera's gesture bindings, which can't be written back from Linux.
  - Whiteboard and Overhead modes: untested.
  - The camera's hardware flip: it had no visible effect.
- The vendor-control protocol was verified on one Link 2 whose mode record is 61 bytes. Other firmware versions may differ.

## Credits

The vendor extension-unit protocol was worked out by these projects:

- [janszafranski/link2ctl](https://github.com/janszafranski/link2ctl)
- [battistaar/insta360_link_control](https://github.com/battistaar/insta360_link_control)
- [vrwallace/Insta360-Link-1-and-2-Controller-for-Linux](https://github.com/vrwallace/Insta360-Link-1-and-2-Controller-for-Linux)

Not affiliated with or endorsed by Insta360.

## License

MIT
