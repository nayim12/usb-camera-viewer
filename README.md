# USB camera viewer for Linux

A camera window and a web page in one Python program. Both show the same camera at the same time.

I made it for a Radxa Cubie A7Z with an IMX577 USB camera. It needs only Python and GTK 3.

![The camera window while recording](window.png)

## What it does

- **Live picture** that fills the window, with floating controls you can hide
- **Resolution and speed** from the modes the camera offers
- **Photos** in full resolution, exactly as the camera sent them
- **Video recording** without loss of quality: the camera's own JPEG pictures go unchanged into a `.mov` file, with their real times. There is no sound.
- **Digital zoom** up to 10x with the mouse wheel, drag to move
- **Rotation** in 90° steps, also for photos and videos, and **mirror** for the view only
- **Web page** with the same controls, for phones and other computers
- **Finds the camera again** after it was unplugged

![The web page](web-page.jpg)

## What you need

- Linux with a desktop for the window. The web page also works without one.
- A USB camera that sends MJPEG
- `python3-gi` and GTK 3

I have tested it with one camera on one board: Debian 13, Python 3.13, X11. Other MJPEG cameras should work but are not tested.

## Start

```sh
sudo apt install git python3-gi gir1.2-gtk-3.0
git clone https://github.com/nayim12/usb-camera-viewer
cd usb-camera-viewer
python3 camera-test.py
```

If no camera is found, your user may not be in the `video` group: `sudo usermod -aG video $USER`, then sign in again.

Photos go to `~/Pictures` and videos to `~/Videos`. Photos taken on the web page download to the device you are using.

**Full screen:** F11, back with Esc.

## Settings

At the moment these are lines in `camera-test.py`:

| Line | Meaning |
|---|---|
| `START = (3840, 2160, 30)` | size and speed at the start, if the camera has them |
| `START_ANGLE = 180` | rotation at the start. My camera is mounted upside down, so **you probably want 0** |
| `PORT = 8080` | port of the web page, while the window is open |

## Web page

While the window is open, the page is at `http://<address of the computer>:8080`. The window shows the address under "Web page" and has a switch to turn it off.

**The page has no password and no encryption.** Everybody in your home network can watch, record, and change the settings. The program answers only private network addresses. Do not forward the port to the internet.

**Without the window:** `python3 camera-web.py` shows only the page. The camera then runs only while somebody is watching. If a window opens, it takes over the page and gives it back when it closes.

**Start at boot:** run this in the folder with the files.

```sh
sed -e "s#^User=.*#User=$USER#" -e "s#/home/radxa#$PWD#g" camera-web.service | sudo tee /etc/systemd/system/camera-web.service
sudo systemctl daemon-reload
sudo systemctl enable --now camera-web
```

This does not work if the path of the folder contains spaces.

## The IMX577 camera

The program has extra functions for one camera, the OPENAICAM with USB id `2b16:6689`, version 11.13: exposure and gain by hand, speeds between the listed ones, and "Full auto", which slows the pictures down when it is dark. For this it changes settings of the sensor over USB while it runs. These changes are temporary.

My camera runs a firmware that I modified for higher speeds, for example 1080p at 120 fps and 720p at 240 fps. The tools to make it from your own camera's firmware are in [imx577-usb-camera-firmware](https://github.com/nayim12/imx577-usb-camera-firmware). The finished firmware is not published, because it is based on the manufacturer's. A camera with the original firmware has the same id and does not offer all these speeds. I have not tested the current program with it.

## Speed on the Cubie A7Z

The camera's full speed goes into recordings and to the web page. The window draws less, because decoding takes time:

| Camera | Window alone | Window while the web page streams |
|---|---|---|
| 4K at 30 fps | about 19 per second | about 17 per second |
| 1080p at 60 fps | about 28 per second | about 25 per second |

In short tests of 6 to 11 seconds, recordings lost no pictures at 4K 30 fps, 1080p 120 fps and 720p 240 fps. 4K needs about 1.3 GB per minute in a dark scene, and more in bright light.

On the web page, 4K at 30 fps needs up to 140 Mbit/s. A slower connection skips pictures instead of falling behind.

## Licence

[MIT](LICENSE): you may use, change and share this, also commercially, if you keep the licence text. There is no warranty.
