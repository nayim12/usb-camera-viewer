#!/usr/bin/env python3
"""Camera test window for USB cameras: live picture, resolution, speed, photos.
Needs only python3-gi and GTK 3. Photos go to ~/Pictures, videos to ~/Videos.

The IMX577 camera with own firmware (OPENAICAM, 2b16:6689) gets more speeds and a brightness control that keeps
the speed: the program changes the sensor over USB while it runs. That is temporary, the camera itself is not changed.
Firmware version 3 starts its fast speeds itself; with version 2 the sensor area and speed are changed live.
  camera-test.py --test [W H [FPS]]    try all speeds without a window, pictures go to ~/camera-speeds"""
import ctypes, errno, fcntl, glob, ipaddress, json, mmap, os, queue, select, shutil, signal, socket, struct, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
import gi
gi.require_version('Gdk', '3.0')
gi.require_version('Gtk', '3.0')
gi.require_version('GdkPixbuf', '2.0')
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk

PHOTOS = os.path.expanduser('~/Pictures')
VIDEOS = os.path.expanduser('~/Videos')
MJPG = struct.unpack('<I', b'MJPG')[0]
KEEP_SPEED = 0x009a0903                                # "exposure, dynamic framerate": 1 = may slow down in dim light


def ioctl(f, code, data):
    while True:
        try:
            return fcntl.ioctl(f, code, data)
        except InterruptedError:
            pass


def find_cameras():
    """[(device, name, [(width, height, (pictures per second, ...)), ...])] of all cameras that send MJPG"""
    found = []
    for dev in sorted(glob.glob('/dev/video*'), key=lambda d: int(d[10:] or 0)):
        try:
            f = os.open(dev, os.O_RDWR | os.O_NONBLOCK)
        except OSError:
            continue
        try:
            b = bytearray(104)
            ioctl(f, 0x80685600, b)
            if not struct.unpack_from('<I', b, 88)[0] & 1:
                continue                               # not a picture device
            sizes = []
            for i in range(60):
                s = bytearray(44)
                struct.pack_into('<II', s, 0, i, MJPG)
                try:
                    ioctl(f, 0xC02C564A, s)
                except OSError:
                    break
                w, h = struct.unpack_from('<II', s, 12)
                rates = set()
                for k in range(40):
                    r = bytearray(52)
                    struct.pack_into('<IIII', r, 0, k, MJPG, w, h)
                    try:
                        ioctl(f, 0xC034564B, r)
                    except OSError:
                        break
                    kind, n, d = struct.unpack_from('<III', r, 16)
                    if kind == 1 and n:
                        rates.add(round(d / n))
                if not any(x[:2] == (w, h) for x in sizes):
                    sizes.append((w, h, tuple(sorted(rates - {0})) or (0,)))
            if sizes:
                found.append((dev, b[16:48].split(b'\0')[0].decode('utf-8', 'replace').split(':')[0],
                              sorted(sizes, key=lambda x: -x[0] * x[1])))
        except OSError:
            pass
        finally:
            os.close(f)
    return found


SLOW = (5, 10, 15, 20, 25, 30)
SMALL = SLOW + (40, 50, 60, 75, 90, 100, 110, 120)
# size: (speeds with the whole view, speeds with only the middle of the sensor, sensor area for those, part of the view)
SPEEDS = {(3840, 3024): ((5, 10, 15, 20), (), None, 0), (3840, 2160): (SLOW, (), None, 0),
          (2592, 1944): (SLOW + (40,), (50,), (2600, 1952), 90), (2048, 1536): (SLOW + (40,), (50, 60), (2312, 1736), 80),
          (1600, 1200): (SLOW + (40,), (50, 60), (2312, 1736), 80),
          (1920, 1080): (SMALL, (), None, 0), (1280, 720): (SMALL, (150, 180, 200, 240), (1288, 728), 67),
          (1024, 768): (SMALL, (), None, 0), (640, 480): (SMALL, (), None, 0), (640, 360): (SMALL, (), None, 0)}
# firmware version 3: part of the view for each size (100 = all of it), and speeds between the ones the camera lists
VIEW = {(2592, 1944): 90, (2560, 1440): 67, (2048, 1536): 80, (1280, 720): 67}
BETWEEN = (1, 2, 5, 10, 15, 20, 25, 30, 40, 50, 60, 75, 90, 100, 110, 120, 150, 180, 200, 240)
REAL = {(3840, 3024): 20.59}                           # real top speed where it differs from the listed one
CLOCK = 840e6                                          # the sensor counts its line time with this clock
EXPOSURE_MODE = 0x009a0901


def debug(*what):
    if os.environ.get('CAMERA_DEBUG'):
        print('   ', round(time.monotonic(), 2), *what, flush=True)


def version3(sizes):
    return any(s[:2] == (2560, 1440) for s in sizes)


def special(dev):
    """True if this is the IMX577 camera whose speed this program can change"""
    try:
        d = os.path.realpath('/sys/class/video4linux/%s/device/..' % os.path.basename(dev))
        return [open('%s/%s' % (d, n)).read().strip() for n in ('idVendor', 'idProduct', 'bcdDevice')] == ['2b16', '6689', '1113']
    except OSError:
        return False


class Sensor:
    """Temporary changes of the sensor and picture chip over the camera's USB service control.
    The sensor answers only while the camera sends pictures."""

    def __init__(self, f):
        self.f, self.lock = f, threading.Lock()
        if [struct.unpack('<H', self.ask(n, 0x85, b'\0\0'))[0] for n in range(2, 6)] != [2, 1, 2, 2]:
            raise OSError('this camera has no speed control')

    def ask(self, number, what, data):
        buf = ctypes.create_string_buffer(bytes(data), len(data))
        ioctl(self.f, 0xC0107521, bytearray(struct.pack('BBBxHxxQ', 4, number, what, len(data), ctypes.addressof(buf))))
        return buf.raw

    def get(self, reg):                                # sensor, 2 bytes
        v = 0
        for i in (0, 1):
            self.ask(4, 1, struct.pack('<H', reg + i))
            v = v << 8 | self.ask(5, 0x81, b'\0\0')[0]
        return v

    def put(self, reg, v, n=2):
        for i in range(n):
            self.ask(4, 1, struct.pack('<H', reg + i))
            self.ask(5, 1, struct.pack('<H', v >> 8 * (n - 1 - i) & 255))

    def chip(self, a):                                 # picture chip, 1 byte
        self.ask(2, 1, struct.pack('<H', a))
        return self.ask(3, 0x81, b'\0')[0]

    def chip2(self, a):
        return self.chip(a) | self.chip(a + 1) << 8

    def chip_put(self, a, *values):                    # 2 bytes each, low byte first
        for k, v in enumerate(values):
            for i in (0, 1):
                self.ask(2, 1, struct.pack('<H', a + 2 * k + i))
                self.ask(3, 1, bytes([v >> 8 * i & 255]))

    def chip_byte(self, a, v):
        self.ask(2, 1, struct.pack('<H', a))
        self.ask(3, 1, bytes([v]))

    def length(self, lines):
        """The camera's own brightness control works with this number, and keeps it even after a restart"""
        with self.lock:
            self.chip_byte(0x8C3, lines >> 8)
            self.chip_byte(0x8C4, lines & 255)

    @staticmethod
    def meter(w, h):
        """Cell size of the 16 x 16 light meter for this picture area, as the camera works it out itself"""
        return [max(10, min(255, (v - 26 >> 4) - 1)) for v in (w, h)]

    def together(self, values):                        # the sensor uses them all from the same picture on
        with self.lock:
            self.put(0x104, 1, 1)
            for reg, v in values:
                self.put(reg, v)
            self.put(0x104, 0, 1)

    def slow_down(self, w, h, start, fps):
        """Version 3: the camera runs at the listed speed "start"; a longer pause between pictures gives fps"""
        normal = self.chip(0x8C3) << 8 | self.chip(0x8C4)      # the sensor itself may already be slowed down by dim light
        if not 800 < normal < 4000:
            raise OSError('unexpected picture length, speed not changed')
        real = REAL.get((w, h), start)
        self.normal, self.line = normal, normal * real
        lines = min(65000, max(normal, round(normal * real / fps)))      # the sensor counts to 65535
        if lines != normal:
            self.length(lines)
        if lines != self.get(0x340):
            self.together([(0x340, lines)])
        self.lines = lines
        return (lines - 30) / self.line, True

    def set_speed(self, w, h, fps):
        """Returns the longest exposure in seconds that still keeps this speed"""
        full, middle, area, _ = SPEEDS[w, h]
        lines, clocks = self.get(0x340), self.get(0x342)
        debug('before', [self.get(a) for a in (0x340, 0x342, 0x202, 0x408, 0x40C, 0x40E, 0x34C, 0x34E)], [self.chip2(a) for a in (0x2720, 0x2722, 0x2724, 0x2726, 0x27E3, 0x27E5, 0x21A4, 0x21A6)])
        sw, sh = self.get(0x40C), self.get(0x34E)
        normal = CLOCK / lines / clocks
        self.normal = lines
        small = (sw, sh, clocks) == (1928, 1088, 12000)
        if fps > normal + 1 and not small and (sw, sh, clocks) != (3848, 2168, 12500):
            raise OSError('the camera has other firmware, speed not changed')
        new, part, least = [], None, clocks
        if fps in middle:
            part, (sw, sh) = area, area
            least = {1288: 4240, 2312: 7320, 2600: 8172}[sw]
        elif small:
            least = 6116
        elif fps > normal + 1:                         # whole view, but leave out the columns that are not used
            part, (sw, sh) = True, (2892, 2168)
            least = 9000
        if part:
            cw, ch = min(sw - 4, 2884), sh - 4         # what the picture chip uses, 4 less again for its scaler
            fx, fy = (-(-65536 * o // i) & 0xFFFF for o, i in ((w, cw - 4), (h, ch - 4)))
            if small:
                y = 472 + 1088 - sh
                new = [(0x346, y), (0x34A, y + 2 * sh - 1), (0x408, (1928 - sw) // 2 & ~1)]
                shade = [self.chip2(0x2116) + (1924 - cw) // 2, self.chip2(0x2118) + (1084 - ch) // 2]
            else:
                y = 476 + (2168 - sh) // 2
                new = [(0x346, y), (0x34A, y + sh), (0x408, (3848 - sw) // 2 & ~1), (0x40A, 0)]
                shade = [(3844 - cw) // 2, (3044 - ch) // 2]
            new += [(0x40C, sw), (0x40E, sh), (0x34C, sw), (0x34E, sh)]
            # the order and the pause matter: without them the pictures lose their beginning
            if self.meter(self.chip2(0x21A4), self.chip2(0x21A6)) != [self.chip(0x32A2), self.chip(0x32A3)]:
                raise OSError('unexpected light meter settings, speed not changed')
            self.chip_put(0x21A4, cw - 4, ch - 4)
            self.chip_put(0x2116, *shade)
            self.chip_put(0x21B0, fx, fy, fx, fy)
            self.chip_byte(0x21B8, 0x5A | (w < cw - 4) | (h < ch - 4) << 2)
            self.chip_byte(0x3181, 1)
            time.sleep(0.2)
            self.chip_put(0x2720, 2, 2, cw, ch)
            self.chip_put(0x27E3, sw * 10 // 8, sh + 1)
            for a, v in zip((0x32A2, 0x32A3), self.meter(cw - 4, ch - 4)):
                self.chip_byte(a, v)
        clocks = max(least, min(clocks, int((1 / fps - 0.001) * CLOCK / sh) & ~3))      # 1 ms pause between pictures
        lines = round(CLOCK / fps / clocks)
        if new:                                        # first the area, then the speed: both at once can stop the camera
            self.together(new)
            time.sleep(0.15)
        self.length(lines)
        self.together([(0x340, lines), (0x342, clocks)])
        self.line = CLOCK / clocks                     # lines per second
        return (lines - 30) * clocks / CLOCK, fps > normal + 1


def start_speed(w, h, listed, fps):
    """The slowest speed in the camera's own list that can be slowed down to fps"""
    if (w, h) in REAL:
        return max(listed)
    return min([r for r in listed if r >= fps] or [max(listed)])


class Film(threading.Thread):
    """Writes the camera's own JPEG pictures, unchanged and with their real times, into a QuickTime file (.mov)"""
    SCALE, ROOM = 90000, 400e6                         # time units per second; bytes that may wait for a slow disk

    def __init__(self, path, size, angle):
        super().__init__(daemon=True)
        self.path, self.size, self.angle = path, size, angle
        self.todo, self.waiting, self.lock = queue.Queue(), 0, threading.Lock()
        self.sizes, self.times, self.bytes, self.lost, self.error, self.done = [], [], 0, 0, '', False
        self.file = open(path, 'wb')
        self.file.write(struct.pack('>I4s4sI4s', 20, b'ftyp', b'qt  ', 512, b'qt  ') + struct.pack('>I4sQ', 1, b'mdat', 16))
        self.begin = self.file.tell()
        self.start()

    def add(self, data, when):
        if self.done or self.error:
            return
        with self.lock:
            if self.waiting + len(data) > self.ROOM:
                self.lost += 1
                return
            self.waiting += len(data)
        self.todo.put((data, when))

    def run(self):
        while True:
            item = self.todo.get()
            if item is None:
                break
            data, when = item
            if not self.error:
                try:
                    self.file.write(data)
                    self.sizes.append(len(data))
                    self.times.append(when)
                    self.bytes += len(data)
                except OSError as e:
                    self.error = e.strerror or str(e)
            with self.lock:
                self.waiting -= len(data)
        try:                                           # the list of all pictures comes last
            end = self.begin + self.bytes
            self.file.seek(end)
            self.file.truncate()
            if self.sizes:
                self.file.write(self.index())
                self.file.seek(self.begin - 8)
                self.file.write(struct.pack('>Q', 16 + self.bytes))
            self.file.flush()
            os.fsync(self.file.fileno())
        except OSError as e:
            self.error = self.error or e.strerror or str(e)
        finally:
            self.file.close()
        if not self.sizes:
            os.remove(self.path)

    def finish(self):
        self.done = True
        self.todo.put(None)
        self.join()

    def seconds(self):
        return self.times[-1] - self.times[0] if self.times else 0

    def index(self):
        def atom(name, *parts):
            body = b''.join(parts)
            return struct.pack('>I4s', len(body) + 8, name) + body

        n, (w, h) = len(self.sizes), self.size
        ticks = [round((t - self.times[0]) * self.SCALE) for t in self.times]
        steps = [max(1, b - a) for a, b in zip(ticks, ticks[1:])]
        steps.append(steps[-1] if steps else self.SCALE // 30)
        runs = []
        for d in steps:
            if runs and runs[-1][1] == d:
                runs[-1][0] += 1
            else:
                runs.append([1, d])
        place, places = self.begin, []
        for size in self.sizes:
            places.append(place)
            place += size
        long, one = sum(steps), 0x10000
        a, b, c, d, x, y = {0: (1, 0, 0, 1, 0, 0), 90: (0, 1, -1, 0, h, 0), 180: (-1, 0, 0, -1, w, h), 270: (0, -1, 1, 0, 0, w)}[self.angle]
        turn = struct.pack('>9i', a * one, b * one, 0, c * one, d * one, 0, x * one, y * one, 0x40000000)
        plain = struct.pack('>9i', one, 0, 0, 0, one, 0, 0, 0, 0x40000000)
        now = int(time.time()) + 2082844800            # QuickTime counts from 1904
        kind = struct.pack('>6xHHH4sIIHHIIIH32sHh', 1, 0, 0, b'\0' * 4, 0, 512, w, h, 72 * one, 72 * one, 0, 1, b'\x0cPhoto - JPEG', 24, -1)
        table = atom(b'stbl', atom(b'stsd', struct.pack('>II', 0, 1), atom(b'jpeg', kind)),
                     atom(b'stts', struct.pack('>II', 0, len(runs)), b''.join(struct.pack('>II', *x) for x in runs)),
                     atom(b'stsc', struct.pack('>IIIII', 0, 1, 1, 1, 1)),
                     atom(b'stsz', struct.pack('>III', 0, 0, n), struct.pack('>%dI' % n, *self.sizes)),
                     atom(b'co64', struct.pack('>II', 0, n), struct.pack('>%dQ' % n, *places)))
        info = atom(b'minf', atom(b'vmhd', struct.pack('>IHHHH', 1, 0, 0, 0, 0)),
                    atom(b'dinf', atom(b'dref', struct.pack('>II', 0, 1), atom(b'url ', struct.pack('>I', 1)))), table)
        media = atom(b'mdia', atom(b'mdhd', struct.pack('>IIIIIHH', 0, now, now, self.SCALE, long, 0, 0)),
                     atom(b'hdlr', struct.pack('>I4s4s12x', 0, b'mhlr', b'vide'), b'\0'), info)
        track = atom(b'trak', atom(b'tkhd', struct.pack('>IIIIII8xHHHH', 7, now, now, 1, 0, long, 0, 0, 0, 0), turn, struct.pack('>II', w * one, h * one)), media)
        return atom(b'moov', atom(b'mvhd', struct.pack('>IIIIIIH10x', 0, now, now, self.SCALE, long, one, 256), plain, struct.pack('>24xI', 2)), track)


class Camera(threading.Thread):
    """Reads pictures from the camera; the newest one is in self.last."""

    def __init__(self, dev, width, height, fps, keep_speed, show, failed, ask=0):
        """fps: speed to set live (special camera), ask: speed to request from the camera itself, 0 = its normal one"""
        super().__init__(daemon=True)
        self.dev, self.size, self.fps, self.keep_speed = dev, (width, height), fps, keep_speed
        self.show, self.failed = show, failed
        self.halt, self.last, self.times, self.damaged, self.lost, self.count = threading.Event(), b'', [], 0, 0, 0
        self.f, self.problem, self.own, self.longest, self.exposure, self.gain, self.sensor = None, '', False, 0, 0, 1, None
        self.seen, self.ask = 0, ask
        self.film = None                               # a Film while recording
        self.feed = None                               # gets every picture, for the web page
        self.slow = max(1, 5 / (fps or 5))             # waiting times get longer below 5 fps
        self.full, self.lines = False, 0               # full auto: may also slow the pictures down
        self.want, self.changed = (0, 0), 0            # exposure in seconds and gain: 0 = automatic, -1 = the longest possible

    def control(self, what, value):
        try:
            ioctl(self.f, 0xC008561C, bytearray(struct.pack('<Ii', what, value)))
        except (OSError, TypeError) as e:              # this camera does not have the setting
            debug('control %X = %s: %s' % (what, value, e))

    def run(self):
        viewer = threading.Thread(target=self.view, daemon=True)
        viewer.start()
        try:
            for attempt in range(1, 6):
                why = self.stream(attempt == 5)
                debug('attempt', attempt, why)
                if not why or self.halt.is_set():
                    break
        except OSError as e:
            if not self.halt.is_set():
                GLib.idle_add(self.failed, self, e.strerror or str(e))

    def view(self):
        """Hands the newest picture over for display. Own thread, so that decoding never holds up the camera."""
        seen = None
        while not self.halt.is_set():
            data = self.last
            if data is seen or not data:
                time.sleep(0.004)
                continue
            seen = data
            self.show(self, data)

    def stream(self, final):
        """Runs until stopped. Returns a reason if the new speed did not start well and a restart can help."""
        f, maps, on, change = None, [], False, self.fps and (*self.size, self.fps)
        sensor = None
        try:
            f = self.f = os.open(self.dev, os.O_RDWR | os.O_NONBLOCK)
            b = bytearray(208)
            struct.pack_into('<I', b, 0, 1)
            struct.pack_into('<IIII', b, 8, *self.size, MJPG, 1)
            ioctl(f, 0xC0D05605, b)
            if self.ask:
                b = bytearray(204)
                struct.pack_into('<IIIII', b, 0, 1, 0, 0, 1, self.ask)
                try:
                    ioctl(f, 0xC0CC5616, b)
                except OSError as e:                   # this camera has only one speed
                    debug('speed', e)
            self.control(KEEP_SPEED, 0 if self.keep_speed else 1)
            if change:
                self.control(EXPOSURE_MODE, 3)
            b = bytearray(20)
            struct.pack_into('<III', b, 0, 8, 1, 1)
            ioctl(f, 0xC0145608, b)
            for i in range(struct.unpack_from('<I', b)[0]):
                q = self.buffer(i)
                ioctl(f, 0xC0585609, q)
                maps.append(mmap.mmap(f, struct.unpack_from('<I', q, 72)[0], offset=struct.unpack_from('<I', q, 64)[0]))
                ioctl(f, 0xC058560F, q)
            ioctl(f, 0x40045612, struct.pack('<i', 1))
            on, seen, wait, bad, number = True, time.monotonic(), 8 if change else 0, 0, None
            fresh = False                              # True just after a speed change, until it has proved itself
            while not self.halt.is_set():
                if not select.select([f], [], [], 0.2)[0]:
                    quiet = time.monotonic() - seen
                    if fresh and quiet > 0.8 * self.slow and not final:
                        return 'no pictures'
                    if quiet > 5 * self.slow:
                        raise OSError('the camera sends no picture')
                    continue
                q = self.buffer(0)
                try:
                    ioctl(f, 0xC0585611, q)
                except BlockingIOError:
                    time.sleep(0.01)
                    if time.monotonic() - seen > 5 * self.slow:
                        raise OSError('the camera sends no picture')
                    continue
                i, _, used, flags = struct.unpack_from('<IIII', q)
                stamp = struct.unpack_from('<qq', q, 24)
                n = struct.unpack_from('<I', q, 56)[0]
                data = maps[i][:used]
                ioctl(f, 0xC058560F, q)
                seen = time.monotonic()
                if wait:                               # first pictures, before and just after the change
                    wait -= 1
                    if not wait and change:
                        try:
                            sensor, self.lines = Sensor(f), 0
                            w, h, fps = change
                            self.longest, fast = sensor.slow_down(w, h, self.ask, fps) if self.ask else sensor.set_speed(w, h, fps)
                            if fast:                   # the camera's own brightness control would slow it down again
                                self.control(EXPOSURE_MODE, 1)
                                self.sensor, self.own = sensor, True
                                self.expose(min(self.longest, 0.004), 1)
                            fresh = True
                            debug('set', self.longest, fast, [sensor.get(a) for a in (0x340, 0x342, 0x202, 0x408, 0x40C, 0x40E, 0x34C, 0x34E)], [sensor.chip2(a) for a in (0x2720, 0x2722, 0x2724, 0x2726, 0x27E3, 0x27E5, 0x21A4, 0x21A6)])
                        except OSError as e:
                            self.problem = str(e.strerror or e)
                        change, wait, seen = None, 12 if self.slow == 1 else 3, time.monotonic()
                    continue
                if number is not None:
                    self.lost += n - number - 1
                number = n
                if flags & 0x40 or not data.startswith(b'\xff\xd8'):
                    self.damaged += 1
                    bad += 1
                    if fresh and bad > 5 and not final:
                        self.damaged = self.lost = 0
                        return 'damaged pictures'
                    continue
                bad, fresh = 0, fresh and self.count < 30
                self.count += 1
                self.last = data
                t = stamp[0] + stamp[1] / 1e6
                film = self.film
                if film:
                    film.add(data, t)
                if self.feed:
                    self.feed(data)
                self.times = [x for x in self.times if t - x < 2 * self.slow] + [t]
                self.seen = seen
        finally:
            if sensor and hasattr(sensor, 'normal'):
                try:
                    sensor.length(sensor.normal)
                except OSError:
                    pass
            if f is not None and self.own:             # leave the camera as other programs expect it
                self.own = False
                self.control(EXPOSURE_MODE, 3)
            if on:
                try:
                    ioctl(f, 0x40045613, struct.pack('<i', 1))
                except OSError:
                    pass
            for m in maps:
                m.close()
            self.f = None
            if f is not None:
                os.close(f)

    def expose(self, seconds, gain):
        """Exposure time and gain go straight to the sensor. The camera's own exposure control stops working when
        the sensor area is changed, and its gain control does nothing at all."""
        s = self.sensor
        self.exposure, self.gain = max(0.0001, min(seconds, self.longest)), max(1, min(gain, 16))
        try:
            s.together([(0x202, round(self.exposure * s.line)), (0x204, round(1024 - 1024 / self.gain))])
        except OSError as e:
            debug('exposure', e)

    def expose_slow(self, seconds, gain):
        """Like expose, but the time for one picture grows with the exposure"""
        s = self.sensor
        lines = max(s.lines, min(65000, round(seconds * s.line) + 30))
        self.exposure, self.gain = max(0.0001, min(seconds, (lines - 30) / s.line)), max(1, min(gain, 16))
        self.changed = time.monotonic()
        values = [(0x202, round(self.exposure * s.line)), (0x204, round(1024 - 1024 / self.gain))]
        try:
            if lines != (self.lines or s.lines):
                s.length(lines)
                values.insert(0, (0x340, lines))
            s.together(values)
            if lines != self.lines:
                self.times = self.times[-1:]           # measure the new speed from here
            self.lines, self.slow = lines, max(1, 5 * lines / s.line)
        except OSError as e:
            debug('exposure', e)

    def full_auto(self, mean):
        """Order: exposure at the chosen speed, gain up to 8, slower down to 5 fps, gain up to 16, slower down to 1 fps"""
        if 145 < mean < 183:
            return
        k = 0.2 if mean > 245 else max(0.3, min(3, (164 / max(mean, 1)) ** 1.5))
        total, most = self.exposure * self.gain * k, min(1, 64970 / self.sensor.line)
        near, far = self.longest, min(most, max(self.longest, 0.2))
        if total <= near * 8:
            seconds = min(total, near)
            if seconds >= 0.01 and total <= int(seconds * 100) / 100 * 8:
                seconds = int(seconds * 100) / 100     # whole 1/100 s: no flicker from 50 Hz lamps
        elif total <= far * 8:
            seconds = total / 8
        else:
            seconds = max(far, min(most, total / 16))
        gain = max(1, min(16, total / seconds))
        if abs(seconds / self.exposure - 1) > 0.02 or abs(gain / self.gain - 1) > 0.02:
            self.expose_slow(seconds, gain)

    def brightness(self, mean):
        """Own brightness control. mean: 0 to 255. Longer exposure first, then gain; what is fixed by hand stays."""
        period = self.lines / self.sensor.line if self.own and self.lines else 1 / (self.fps or 30)
        if not self.own or time.monotonic() - self.changed < 2.5 * period:     # the last change is not visible yet
            return
        if self.full and self.ask:
            self.full_auto(mean)
            return
        if self.lines and self.lines != self.sensor.lines:      # full auto was switched off: back to the chosen speed
            self.expose_slow(min(self.exposure, self.longest), self.gain)
            return
        seconds, gain = self.want
        if seconds:
            seconds = self.longest if seconds < 0 else min(seconds, self.longest)
        k = 1 if 150 < mean < 178 else max(0.5, min(1.8, (164 / max(mean, 1)) ** 1.5))
        if seconds:
            gain = gain or self.gain * k
        elif gain:
            seconds = self.exposure * k
        elif k == 1:
            return
        else:
            total = self.exposure * self.gain * k
            seconds = min(total, self.longest)
            if seconds >= 0.01 and total <= int(seconds * 100) / 100 * 16:
                seconds = int(seconds * 100) / 100     # whole 1/100 s: no flicker from 50 Hz lamps
            gain = total / seconds
        seconds, gain = max(0.0001, min(seconds, self.longest)), max(1, min(gain, 16))
        if abs(seconds / self.exposure - 1) > 0.001 or abs(gain / self.gain - 1) > 0.001:
            self.changed = time.monotonic()
            self.expose(seconds, gain)

    @staticmethod
    def buffer(i):
        q = bytearray(88)
        struct.pack_into('<II', q, 0, i, 1)
        struct.pack_into('<I', q, 60, 1)
        return q

    def speed(self):
        t = self.times
        if len(t) < 3 and self.own and self.lines and self.full:
            return self.sensor.line / self.lines       # just changed: the speed that was set, until it is measured
        return (len(t) - 1) / (t[-1] - t[0]) if len(t) > 2 and time.monotonic() - self.seen < 2 * self.slow else 0


def mean(picture):
    s = picture.scale_simple(16, 12, GdkPixbuf.InterpType.BILINEAR)
    d, row, n = s.get_pixels(), s.get_rowstride(), s.get_n_channels()
    return sum(d[y * row + x * n + c] for y in range(12) for x in range(16) for c in range(3)) / 576


def turned(jpeg, angle):
    """The same JPEG with a note for picture viewers to show it turned clockwise; the picture data stays untouched"""
    way = {90: 6, 180: 3, 270: 8}.get(angle)
    if not way:
        return jpeg
    note = b'Exif\0\0II*\0' + struct.pack('<IHHHIHHI', 8, 1, 0x112, 3, 1, way, 0, 0)
    return jpeg[:2] + b'\xff\xe1' + struct.pack('>H', len(note) + 2) + note + jpeg[2:]


START = (3840, 2160, 30)                               # the window opens with this size and speed, if the camera has it
PORT = 8080                                            # of the web page
START_ANGLE = 180                                      # and turned like this: 0, 90, 180 or 270
ZOOMS = (1, 1.25, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10)
EXPOSURES = [('Automatic', 0), ('Maximum', -1)] + [('1/%d s' % n, 1 / n) for n in (2, 5, 10, 25, 50, 100, 200, 500, 1000, 2000, 5000)]
GAINS = [('Automatic', 0)] + [('%d x' % n, n) for n in (1, 2, 4, 8, 16)]


LOOK = b"""
window { background: #14171b; color: #e9ecef; }
.stage { background: #0b0d0f; }
scrolledwindow.panel, .panel viewport { background: transparent; border: none; }
.card { background: rgba(22, 26, 31, 0.84); border: 1px solid rgba(255, 255, 255, 0.10); border-radius: 12px; padding: 12px; }
.head { font-weight: bold; color: #ffffff; }
.dim { color: #b4bec7; }
.small { font-size: 90%; }
.status { background: rgba(22, 26, 31, 0.84); border: 1px solid rgba(255, 255, 255, 0.10); border-radius: 20px; padding: 7px 18px; }
.rate { font-weight: bold; font-size: 125%; color: #6cb2ff; }
.note { background: rgba(20, 23, 27, 0.88); color: #ffffff; border: 1px solid #3d4750; border-radius: 16px; padding: 7px 16px; }
.say { color: #b9c2ca; font-size: 115%; }
button { background: #323a42; color: #e9ecef; border: 1px solid #3d4750; border-radius: 7px; box-shadow: none; text-shadow: none; padding: 6px 12px; min-height: 22px; }
button:hover { background: #3d4750; }
button:active { background: #48545f; }
button:disabled { background: #282e34; color: #6f7a84; border-color: #2f363d; }
button:focus, switch:focus { outline: 2px solid #6cb2ff; outline-offset: 1px; }
button.icon { padding: 6px 9px; }
button.icon image { color: #e9ecef; }
button.record { background: #d63a3a; border-color: #d63a3a; }
button.record:hover { background: #e24c4c; }
.recording { color: #ff7b7b; font-weight: bold; }
button.main { background: #2f7fe0; border-color: #2f7fe0; color: #ffffff; font-weight: bold; }
button.main:hover { background: #4590ec; }
button.main:active { background: #2569bd; }
switch { background: #3d4750; border: 1px solid #4a5560; border-radius: 14px; }
switch:checked { background: #2f7fe0; border-color: #2f7fe0; }
switch slider { background: #f2f4f6; border: none; border-radius: 14px; box-shadow: none; min-width: 22px; min-height: 22px; }
switch image { color: transparent; }
tooltip { background: #2b3238; color: #e9ecef; border-radius: 6px; }
"""


def row(text, *widgets, wide=False):
    """A line in the panel: name on the left, controls on the right"""
    box = Gtk.Box(spacing=10)
    name = Gtk.Label(label=text, xalign=0)
    name.get_style_context().add_class('dim')
    name.set_size_request(84 if wide else -1, -1)
    box.pack_start(name, not wide, not wide, 0)
    for w in widgets:
        w.set_valign(Gtk.Align.CENTER)
        box.pack_start(w, wide, wide, 0)
    return box


def picture_button(icon, name, more=''):
    """A button with an icon; its name appears when the mouse rests on it"""
    button = Gtk.Button()
    button.get_style_context().add_class('icon')
    relabel(button, icon, name, more)
    return button


def relabel(button, icon, name, more=''):
    button.set_image(Gtk.Image.new_from_icon_name(icon + '-symbolic', Gtk.IconSize.LARGE_TOOLBAR))
    button.set_always_show_image(True)
    button.set_tooltip_text(name + ('\n' + more if more else ''))
    button.get_accessible().set_name(name)             # for screen readers


def card(title, *rows):
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    box.get_style_context().add_class('card')
    if title:
        head = Gtk.Label(label=title, xalign=0)
        head.get_style_context().add_class('head')
        box.pack_start(head, False, False, 0)
    for r in rows:
        box.pack_start(r, False, False, 0)
    return box


class Window(Gtk.Window):
    def __init__(self):
        super().__init__(title='Camera')
        settings, look = Gtk.Settings.get_default(), Gtk.CssProvider()
        settings.set_property('gtk-theme-name', 'Adwaita')         # only for this window: same look with every desktop theme
        settings.set_property('gtk-icon-theme-name', 'Adwaita')
        settings.set_property('gtk-application-prefer-dark-theme', True)
        look.load_from_data(LOOK)
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), look, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.set_default_size(1280, 720)
        self.set_icon_name('camera-web')
        self.cam, self.cams, self.picture, self.waiting, self.filling = None, [], None, False, False
        self.room, self.plain, self.mirrored, self.judged = (960, 540), False, False, 0
        self.rates, self.wanted, self.resizing, self.special, self.v3 = [], START[2], False, False, False
        self.marks, self.choice, self.saying, self.hint, self.lit = [], None, '', '', (0, 0, False)
        self.web, self.server, self.sign = Shared(self), None, None
        self.timer, self.size, self.angle, self.full, self.hold = 0, START[:2], START_ANGLE, False, 0
        self.zoom, self.focus, self.grip = 1, (0.5, 0.5), None            # focus: middle of the visible part, 0 to 1

        # camera
        self.which, self.sizes, self.speeds = Gtk.ComboBoxText(), Gtk.ComboBoxText(), Gtk.ComboBoxText()
        for menu in (self.which, self.sizes, self.speeds):
            for cell in menu.get_cells():
                cell.set_property('ellipsize', 3)      # long names must not widen the panel
        self.sizes.set_tooltip_text('A percentage means: only the middle part of the view, like a closer look')
        again, first = picture_button('view-refresh', 'Find camera'), Gtk.Box(spacing=6)
        first.pack_start(self.which, True, True, 0)
        first.pack_start(again, False, False, 0)
        camera = card('Camera', first, row('Resolution', self.sizes, wide=True), row('Speed', self.speeds, wide=True))

        # light
        self.auto, self.times, self.gains = Gtk.Switch(), Gtk.ComboBoxText(), Gtk.ComboBoxText()
        self.auto.set_tooltip_text('Sets exposure and gain by itself. With too little light it also slows the pictures down,\n'
                                   'to 1 fps if needed. With more light it returns to the chosen speed.')
        self.times.set_tooltip_text('Longer = brighter, but moving things blur. One picture cannot take longer than the speed allows:\n'
                                    '1/30 s at 30 fps, 1 s at 1 fps. "Maximum" always uses all of it.')
        self.gains.set_tooltip_text('More = brighter, but also more noise')
        for menu, rows in ((self.times, EXPOSURES), (self.gains, GAINS)):
            for text, _ in rows:
                menu.append_text(text)
            menu.set_active(0)
            menu.connect('changed', self.new_light)
        self.hand = card('Light', row('Full auto', self.auto), row('Exposure', self.times, wide=True), row('Gain', self.gains, wide=True))

        # view
        tip = ('The mouse wheel zooms where you point. Drag the picture to move it, double click for the whole picture.\n'
               'A higher resolution shows more detail when zoomed. Photos always contain the whole picture.')
        less, self.zoomed, more = picture_button('zoom-out', 'Zoom out', tip), Gtk.Button(label='1 x'), picture_button('zoom-in', 'Zoom in', tip)
        self.zoomed.set_size_request(68, -1)
        self.zoomed.set_tooltip_text('Back to the whole picture')
        zoom = Gtk.Box(spacing=5)
        for w in (less, self.zoomed, more):
            zoom.pack_start(w, False, False, 0)
        self.turn, self.mirror, self.keep = picture_button('object-rotate-right', 'Turn 90\u00b0', 'Photos are saved turned as well.'), Gtk.Switch(), Gtk.Switch()
        self.keep.set_tooltip_text('Faster but darker picture in dim light. Not every camera can do this.')
        self.turned = row('Rotation', self.turn)
        self.show_angle()
        self.keeping = row('Keep speed in dim light', self.keep)
        view = card('View', row('Zoom', zoom), self.turned, row('Mirror', self.mirror), self.keeping)

        photo = picture_button('camera-photo', 'Take photo', 'Saved in full resolution in ' + PHOTOS)
        self.record, self.film = picture_button('media-record', 'Record video', 'Saved in full quality in ' + VIDEOS), None
        self.big, self.hide = picture_button('view-fullscreen', 'Full screen (F11)'), picture_button('sidebar-show-right', 'Hide controls')
        photo.get_style_context().add_class('main')
        tools = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        for w in (photo, self.record, self.big, self.hide):
            tools.pack_start(w, False, False, 0)
        groups = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.share, self.where = Gtk.Switch(active=True), Gtk.Label(xalign=0, selectable=True, can_focus=False, wrap=True)
        self.share.set_tooltip_text('Everybody in the home network can then watch in the browser and change the resolution')
        self.share.connect('notify::active', self.sharing)
        self.where.get_style_context().add_class('dim')
        webcard = card('Web page', row('Share', self.share), self.where)
        for w in (camera, self.hand, view, webcard):
            groups.pack_start(w, False, False, 0)
        self.panel = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True, halign=Gtk.Align.END)      # scrolls in low windows
        self.panel.get_style_context().add_class('panel')
        self.panel.set_size_request(290, -1)
        self.panel.add(groups)
        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, halign=Gtk.Align.END, valign=Gtk.Align.START, margin=14)
        side.pack_start(tools, False, False, 0)
        side.pack_start(self.panel, True, True, 0)

        # picture, with room for a message in the middle
        self.view = Gtk.Image()
        self.frame = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.EXTERNAL, vscrollbar_policy=Gtk.PolicyType.EXTERNAL)
        self.frame.get_style_context().add_class('stage')
        self.touch = Gtk.EventBox()                    # receives the mouse
        self.touch.add(self.view)
        self.touch.add_events(Gdk.EventMask.SCROLL_MASK | Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK | Gdk.EventMask.BUTTON1_MOTION_MASK)
        self.touch.connect('scroll-event', self.wheel)
        self.touch.connect('button-press-event', self.press)
        self.touch.connect('motion-notify-event', self.drag)
        self.touch.connect('button-release-event', lambda *_: setattr(self, 'grip', None))
        self.frame.add(self.touch)                     # lets the window become smaller than the picture
        self.say = Gtk.Label(wrap=True, max_width_chars=46, justify=Gtk.Justification.CENTER, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self.say.get_style_context().add_class('say')
        stage = Gtk.Overlay()
        stage.add(self.frame)
        stage.add_overlay(self.say)
        stage.set_overlay_pass_through(self.say, True)
        self.note = Gtk.Label(ellipsize=3, halign=Gtk.Align.CENTER, valign=Gtk.Align.END, margin=14, margin_bottom=68, no_show_all=True)
        self.note.get_style_context().add_class('note')
        self.note.connect('notify::label', lambda n, _: n.set_visible(bool(n.get_text())))      # small message over the picture
        stage.add_overlay(self.note)
        stage.set_overlay_pass_through(self.note, True)

        # speed and the other numbers
        self.rate, self.info = Gtk.Label(xalign=0), Gtk.Label(xalign=0, ellipsize=3)
        self.rate.get_style_context().add_class('rate')
        self.info.get_style_context().add_class('dim')
        self.low = Gtk.Box(spacing=16, halign=Gtk.Align.START, valign=Gtk.Align.END, margin=14, no_show_all=True)
        self.low.get_style_context().add_class('status')
        self.length = Gtk.Label(no_show_all=True)
        self.length.get_style_context().add_class('recording')
        self.low.pack_start(self.length, False, False, 0)
        for w in (self.rate, self.info):
            w.show()
            self.low.pack_start(w, False, False, 0)
        stage.add_overlay(self.low)
        stage.set_overlay_pass_through(self.low, True)             # the mouse still reaches the picture there
        stage.add_overlay(side)
        self.add(stage)

        self.hide.connect('clicked', self.controls)
        self.record.connect('clicked', self.recording)
        self.big.connect('clicked', self.whole_screen)
        self.connect('key-press-event', self.key)
        self.connect('window-state-event', self.state)
        self.frame.connect('size-allocate', self.resized)
        self.which.connect('changed', self.new_camera)
        self.sizes.connect('changed', self.new_size)
        self.speeds.connect('changed', self.new_speed)
        self.auto.connect('notify::active', self.new_auto)
        self.keep.connect('notify::active', self.start)
        self.mirror.connect('notify::active', lambda b, _: setattr(self, 'mirrored', b.get_active()))
        less.connect('clicked', lambda *_: self.set_zoom(-1))
        more.connect('clicked', lambda *_: self.set_zoom(1))
        self.zoomed.connect('clicked', lambda *_: self.set_zoom(0))
        self.turn.connect('clicked', self.rotate)
        photo.connect('clicked', self.photo)
        again.connect('clicked', self.search)
        self.connect('destroy', self.leave)
        GLib.timeout_add(500, self.tell)
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, s, self.destroy)      # a running video is finished first
        self.show_all()
        self.controls()                                # the side menu starts hidden
        self.sharing()
        GLib.timeout_add(400, self.sharing)
        self.search()

    def sharing(self, *_):
        """Keep the web page running beside the window, on the same address as the server without a window"""
        if not self.sign:
            sign = socket.socket(socket.AF_UNIX)
            try:
                sign.bind('\0camera-window')           # tells the other server to step aside
                self.sign = sign
            except OSError:
                sign.close()
                self.where.set_text('Another camera window is open')
                return True
        on = self.share.get_active()
        if on and not self.server:
            try:
                self.server = Server(PORT, self.web)
            except OSError as e:
                self.where.set_text('Waiting for the address' if e.errno == errno.EADDRINUSE else 'Not possible: %s' % e)
                return True
        elif not on and self.server:
            self.server.end()
            self.server = None
        n = self.web.viewers
        text = 'http://%s:%d\n%s' % (address() or 'no-network', PORT, '%d watching' % n if n else 'Nobody is watching') if on else 'Off'
        if self.where.get_text() != text:
            self.where.set_text(text)
        return True

    def wish(self, n, w, h, fps):
        """Resolution and speed chosen on the web page"""
        sizes = offers(self.cams[n][2], self.marks[n]) if 0 <= n < len(self.cams) else []
        i = next((i for i, z in enumerate(sizes) if (z['w'], z['h']) == (w, h) and fps in z['speeds']), None)
        if i is None:
            raise ValueError('The camera does not offer this')
        self.which.set_active(n)
        self.sizes.set_active(i)
        self.speeds.set_active([r for r, _ in self.rates].index(fps))
        self.wanted = fps

    def recording(self, *_):
        """Start or end a video"""
        if self.film:
            self.end_film()
            return
        try:
            self.film = start_film(self.cam, self.angle)
        except ValueError as e:
            self.tell_note(str(e), 6)
            return
        relabel(self.record, 'media-playback-stop', 'Stop recording')
        self.record.get_style_context().add_class('record')
        self.tell_film()

    def end_film(self, why=''):
        film, self.film = self.film, None
        if not film:
            return
        text = finish_film(self.cam, film)
        relabel(self.record, 'media-record', 'Record video', 'Saved in full quality in ' + VIDEOS)
        self.record.get_style_context().remove_class('record')
        self.length.hide()
        self.tell_note(why + text, 8)

    def tell_film(self):
        film = self.film
        if not film:
            return
        self.length.set_text(film_text(film))
        self.length.show()
        if film.error:
            self.end_film()
        elif shutil.disk_usage(VIDEOS).free < 1e9:
            self.end_film('The disk is almost full. ')

    def controls(self, *_):
        show = not self.panel.get_visible()
        self.panel.set_visible(show)
        self.hide.set_tooltip_text('Hide controls' if show else 'Show controls')
        self.hide.get_accessible().set_name(self.hide.get_tooltip_text())

    def whole_screen(self, *_):
        self.unfullscreen() if self.full else self.fullscreen()

    def state(self, _, e):
        self.full = bool(e.new_window_state & Gdk.WindowState.FULLSCREEN)
        relabel(self.big, *(('view-restore', 'Leave full screen (Esc)') if self.full else ('view-fullscreen', 'Full screen (F11)')))

    def key(self, _, e):
        if e.keyval == Gdk.KEY_F11 or e.keyval == Gdk.KEY_Escape and self.full:
            self.whole_screen()
            return True
        return False

    def tell_note(self, text, seconds=0):
        """Small message over the picture; with seconds nothing else replaces it for that long"""
        if seconds:
            self.web.tell(text)
        if seconds or time.monotonic() > self.hold:
            self.hold = time.monotonic() + seconds
            self.note.set_text(text)

    def message(self, text):
        """In the middle of the empty picture"""
        self.low.hide()
        self.saying = text
        self.say.set_text(text)
        self.rate.set_text('')
        self.info.set_text('')

    def search(self, *_):
        self.stop()
        cams = find_cameras()
        self.marks = [special(dev) for dev, _, _ in cams]
        self.cams = cams
        self.filling = True
        self.which.remove_all()
        for dev, name, _ in self.cams:
            self.which.append_text('%s (%s)' % (name, dev))
        self.filling = False
        self.tell_note('')
        if self.cams:
            self.which.set_active(0)
        else:
            self.sizes.remove_all()
            self.speeds.remove_all()
            self.message('No camera found. Plug it in, the picture then comes by itself.')
            self.soon(3, self.search)

    def new_camera(self, *_):
        if self.filling or self.which.get_active() < 0:
            return
        self.filling = True
        self.sizes.remove_all()
        dev, _, sizes = self.cams[self.which.get_active()]
        self.special = special(dev)
        self.v3 = self.special and version3(sizes)
        self.hand.set_visible(self.v3)
        self.keeping.set_visible(not self.special)        # the special camera always keeps the chosen speed
        for w, h, fps in sizes:
            part = VIEW.get((w, h)) if self.v3 else None
            self.sizes.append_text('%d x %d%s' % (w, h, '   %d %%' % part if part else ''))
        small = [i for i, s in enumerate(sizes) if s[0] <= 1280]
        self.filling = False
        same = [i for i, z in enumerate(sizes) if z[:2] == self.size]
        self.sizes.set_active((same or small or [0])[0])

    def new_size(self, *_):
        """Fill the speed menu with what this resolution can do, keep the chosen speed if possible"""
        if self.filling or self.sizes.get_active() < 0:
            return
        w, h, listed = self.cams[self.which.get_active()][2][self.sizes.get_active()]
        self.size = (w, h)
        if self.v3:
            self.rates = [(r, '%d fps' % r) for r in BETWEEN if r <= max(listed)]
        elif self.special and (w, h) in SPEEDS:
            full, middle, _, part = SPEEDS[w, h]
            self.rates = [(r, '%d fps' % r) for r in full] + [(r, '%d fps, closer view (%d %%)' % (r, part)) for r in middle]
        else:
            self.rates = [(r, '%d fps' % r if r else 'normal') for r in listed]
        self.filling = True
        self.speeds.remove_all()
        for _, text in self.rates:
            self.speeds.append_text(text)
        self.filling = False
        self.resizing = True
        self.speeds.set_active(max([i for i, r in enumerate(self.rates) if r[0] <= self.wanted] or [0]))
        self.resizing = False

    def new_speed(self, *_):
        if self.filling or self.speeds.get_active() < 0:
            return
        if not self.resizing:                          # chosen by hand: remember it for the other resolutions
            self.wanted = self.rates[self.speeds.get_active()][0]
        self.soon(0.25)                                # a moment later, in case the mouse wheel runs through the menu

    def chosen(self):
        """width, height, speed to set live, speed to request from the camera"""
        w, h, listed = self.cams[self.which.get_active()][2][self.sizes.get_active()]
        fps = self.rates[self.speeds.get_active()][0]
        if self.v3:
            return w, h, fps, start_speed(w, h, listed, fps)
        return (w, h, fps, 0) if self.special and (w, h) in SPEEDS else (w, h, 0, fps)

    def to_camera(self, x, y):
        """Turn a distance on the screen into one in the camera's own picture (before turning and mirroring)"""
        if self.mirrored:
            x = -x
        return {0: (x, y), 90: (y, -x), 180: (-x, -y), 270: (-y, x)}[self.angle]

    def look_at(self, x, y):
        edge = 0.5 / self.zoom
        self.focus = tuple(max(edge, min(v, 1 - edge)) for v in (x, y))

    def set_zoom(self, step, at=(0, 0)):
        """One step closer or away (0: whole picture). "at" stays where it is on the screen, 0 = middle, 0.5 = edge"""
        old, x, y = self.zoom, *self.to_camera(*at)
        self.zoom = ZOOMS[max(0, min(ZOOMS.index(old) + step, len(ZOOMS) - 1))] if step else 1
        self.look_at(self.focus[0] + x / old - x / self.zoom, self.focus[1] + y / old - y / self.zoom)
        self.zoomed.set_label('%g x' % self.zoom)

    def wheel(self, box, e):
        step = {Gdk.ScrollDirection.UP: 1, Gdk.ScrollDirection.DOWN: -1}.get(e.direction)
        if step and self.picture:
            a, w, h = box.get_allocation(), self.picture.get_width(), self.picture.get_height()
            self.set_zoom(step, [max(-0.5, min(v, 0.5)) for v in ((e.x - a.width / 2) / w, (e.y - a.height / 2) / h)])
        return True

    def press(self, _, e):
        if e.button == 1 and e.type == Gdk.EventType._2BUTTON_PRESS:
            self.set_zoom(0)
        elif e.button == 1:
            self.grip = e.x, e.y
        return True

    def drag(self, _, e):
        if self.grip and self.picture:
            x, y = self.to_camera((e.x - self.grip[0]) / self.picture.get_width(), (e.y - self.grip[1]) / self.picture.get_height())
            self.grip = e.x, e.y
            self.look_at(self.focus[0] - x / self.zoom, self.focus[1] - y / self.zoom)
        return True

    def rotate(self, *_):
        self.angle = (self.angle + 90) % 360
        self.show_angle()

    def show_angle(self):
        self.turned.get_children()[0].set_text('Rotation' + ('  %d°' % self.angle if self.angle else ''))

    def light(self):
        return EXPOSURES[self.times.get_active()][1], GAINS[self.gains.get_active()][1]

    def new_light(self, *_):
        self.lit = self.times.get_active(), self.gains.get_active(), self.auto.get_active()
        if self.cam:
            self.cam.want, self.cam.full = self.light(), self.auto.get_active()

    def new_auto(self, *_):
        on = self.auto.get_active()
        for menu in (self.times, self.gains):
            if on:
                menu.set_active(0)
            menu.set_sensitive(not on)
        self.new_light()

    def soon(self, seconds, what=None):
        """Start (or do something else) after a moment; a newer wish replaces the older one"""
        if self.timer:
            GLib.source_remove(self.timer)
        self.timer = GLib.timeout_add(int(seconds * 1000), self.now, what or self.start)

    def now(self, what):
        self.timer = 0
        what()
        return False

    def start(self, *_):
        if self.filling or self.sizes.get_active() < 0 or self.speeds.get_active() < 0:
            return
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = 0
        self.stop()
        dev = self.cams[self.which.get_active()][0]
        w, h, fps, ask = self.chosen()
        self.tell_note('')
        self.cam = Camera(dev, w, h, fps, self.special or self.keep.get_active(), self.arrived, self.failed, ask)
        self.choice = (self.which.get_active(), w, h, self.rates[self.speeds.get_active()][0])
        self.cam.feed = self.web.feed
        self.new_light()
        self.cam.start()

    def stop(self):
        self.end_film()                                # a video has one size and one speed
        cam, self.cam = self.cam, None
        if cam:
            cam.halt.set()
            cam.join(3)
        self.web.picture = b''
        self.picture = None
        self.view.clear()

    def failed(self, cam, why):
        if cam is not self.cam:
            return
        self.stop()
        if 'busy' in why.lower():
            self.message('Another program is using the camera, for example the camera web page. The picture comes as soon as it is free.')
            self.soon(1)
        else:
            self.message('Camera stopped: %s. Check the cable. Looking for it again...' % why)
            self.soon(2, self.search)

    def arrived(self, cam, data):
        """Viewer thread: decode at window size, skip pictures while the last one is not on the screen yet."""
        while self.waiting and not cam.halt.is_set():
            time.sleep(0.002)
        room, angle, zoom, focus, size = self.room, self.angle, self.zoom, self.focus, [1, 1]
        if angle % 180:
            room = room[::-1]

        def fit(loader, w, h):
            k = min(room[0] / w, room[1] / h)
            size[:] = max(1, int(w * k)), max(1, int(h * k))
            if zoom > 1:                               # decode only as large as needed, the rest is cut off below
                k = min(1, k * zoom)
            loader.set_size(max(1, int(w * k)), max(1, int(h * k)))
        loader = GdkPixbuf.PixbufLoader.new_with_type('jpeg')
        loader.connect('size-prepared', fit)
        try:
            loader.write(data)
            loader.close()
        except GLib.Error:
            try:
                loader.close()
            except GLib.Error:
                pass
            return
        picture = loader.get_pixbuf()
        if picture and zoom > 1:
            w, h = picture.get_width(), picture.get_height()
            cw, ch = max(1, int(w / zoom)), max(1, int(h / zoom))
            x, y = (max(0, min(round(f * n - c / 2), n - c)) for f, n, c in ((focus[0], w, cw), (focus[1], h, ch)))
            picture = picture.new_subpixbuf(x, y, cw, ch).scale_simple(*size, GdkPixbuf.InterpType.BILINEAR)
        if picture and cam.own and time.monotonic() - self.judged > 0.15:
            self.judged = time.monotonic()
            cam.brightness(mean(picture))
        if picture and angle:
            picture = picture.rotate_simple(360 - angle)               # GTK counts the other way round
        if picture and self.mirrored:
            picture = picture.flip(True)
        self.waiting = True
        GLib.idle_add(self.put, cam, picture)

    def put(self, cam, picture):
        self.waiting = False
        if cam is self.cam and picture:
            self.picture = picture
            self.view.set_from_pixbuf(picture)

    def resized(self, _, a):
        self.room = (max(a.width, 16), max(a.height, 16))
        self.info.set_max_width_chars(max(8, (a.width - (480 if self.panel.get_visible() else 190) - (110 if self.film else 0)) // 7))          # leave room for the panel

    def tell(self):
        cam = self.cam
        self.tell_film()
        if cam and self.picture:
            self.saying = ''
            self.say.set_text('')
            self.low.show()
            self.rate.set_text('%.1f fps' % cam.speed())
            self.info.set_text(numbers(cam))
            self.hint = hint(cam, self.zoom == 1 and blank(self.picture))
            self.tell_note(self.hint)
        elif cam:
            self.message('Starting the camera...')
        return True

    def photo(self, *_):
        if not (self.cam and self.cam.last):
            self.tell_note('No picture to save', 3)
            return
        name = '%s/%s.jpg' % (PHOTOS, time.strftime('%Y-%m-%d_%H-%M-%S'))
        try:
            os.makedirs(PHOTOS, exist_ok=True)
            with open(name, 'wb') as f:
                f.write(turned(self.cam.last, self.angle))      # full resolution, exactly as the camera sent it
            self.tell_note('Saved: ' + name, 4)
        except OSError as e:
            self.tell_note('Not saved: %s' % e, 6)

    def leave(self, *_):
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = 0
        if self.server:
            self.server.end()
            self.server = None
        self.stop()
        Gtk.main_quit()


def numbers(cam):
    """The status line of the window and the web page"""
    text = ['%d x %d' % cam.size, '%d kB' % (len(cam.last) // 1024), '%d lost' % cam.lost, '%d damaged' % cam.damaged]
    if cam.own:
        text += ['%.1f ms%s' % (cam.exposure * 1000, ' (max)' if cam.exposure > cam.longest * 0.999 and not cam.full else ''), 'gain %.1f' % cam.gain]
        if cam.full and cam.lines and cam.lines > cam.sensor.lines:
            text.append('slowed down for more light')
    return '   \u00b7   '.join(text)


def hint(cam, dark):
    if cam.problem:
        return 'Normal speed only: ' + cam.problem
    return 'Very dark or no detail: is the lens covered? Full auto can help.' if dark else ''


def blank(picture):
    """True if the picture has no detail at all: lens covered, or something right in front of it."""
    s = picture.scale_simple(64, 48, GdkPixbuf.InterpType.BILINEAR)
    d, row, n = s.get_pixels(), s.get_rowstride(), s.get_n_channels()
    g = [[d[y * row + x * n + 1] for x in range(64)] for y in range(48)]
    steps = sorted(abs(g[y][x] - g[y][x + 1]) for y in range(48) for x in range(63))
    return steps[int(len(steps) * 0.98)] < 6


def start_film(cam, angle):
    if not (cam and cam.last):
        raise ValueError('No picture to record')
    try:
        os.makedirs(VIDEOS, exist_ok=True)
        if shutil.disk_usage(VIDEOS).free < 2e9:
            raise ValueError('Not enough free space for a video')
        cam.film = Film('%s/%s.mov' % (VIDEOS, time.strftime('%Y-%m-%d_%H-%M-%S')), cam.size, angle)
    except OSError as e:
        raise ValueError('Cannot record: %s' % e)
    return cam.film


def finish_film(cam, film):
    """End a video, returns what to tell the user"""
    if cam:
        cam.film = None
    film.finish()
    if not film.sizes:
        return 'No video saved: %s' % (film.error or 'no pictures came')
    text = 'Video saved: %s' % film.path
    if film.lost:
        text += '  (%d pictures missing, the disk was too slow)' % film.lost
    if film.error:
        text += '  (ended early: %s)' % film.error
    return text


def film_text(film):
    s = int(film.seconds())
    return '\u25cf %d:%02d   %s' % (s // 60, s % 60, '%.1f GB' % (film.bytes / 1e9) if film.bytes >= 1e9 else '%d MB' % (film.bytes // 1000000))


def offers(sizes, special):
    """Sizes and speeds of a camera for the web page, the same as in the window"""
    v3, out = special and version3(sizes), []
    for w, h, listed in sizes:
        part = VIEW.get((w, h), 100) if v3 else 100
        if v3:
            speeds = [r for r in BETWEEN if r <= max(listed)]
        elif special and (w, h) in SPEEDS:
            speeds = [*SPEEDS[w, h][0], *SPEEDS[w, h][1]]
        else:
            speeds = list(listed)
        out.append({'w': w, 'h': h, 'speeds': speeds, 'part': part})
    return out


class Stage:
    """The newest picture for all browsers"""
    angle = START_ANGLE

    def __init__(self):
        self.news, self.picture, self.number, self.viewers = threading.Condition(), b'', 0, 0
        self.said = 0, ''                              # newest message and its number

    def feed(self, data):
        with self.news:
            self.picture = data
            self.number += 1
            self.news.notify_all()

    def tell(self, text):
        self.said = self.said[0] + 1, text

    def describe(self, cameras, choice, error, cam, hint, film, hand, lit):
        return {'server': os.getpid(), 'cameras': [{'name': n, 'sizes': z} for n, z in cameras], 'choice': choice if cameras else None,
                'error': error, 'running': bool(cam and self.picture), 'viewers': self.viewers, 'angle': self.angle, 'said': self.said,
                'fps': cam.speed() if cam else 0, 'info': numbers(cam) if cam else '', 'hint': hint, 'film': film_text(film) if film else '',
                'hand': hand, 'lit': lit, 'exposures': [t for t, _ in EXPOSURES], 'gains': [t for t, _ in GAINS], 'zooms': ZOOMS}


class Shared(Stage):
    """The window's camera for the browsers. The window always decides; wishes from the page go through its menus."""

    def __init__(self, window):
        super().__init__()
        self.window, self.count = window, threading.Lock()

    @property
    def angle(self):
        return self.window.angle

    def watch(self, come):
        with self.count:
            self.viewers += 1 if come else -1

    def state(self):
        w = self.window
        return self.describe([(name, offers(sizes, mark)) for (_, name, sizes), mark in zip(w.cams, w.marks)], w.choice, w.saying, w.cam,
                             w.hint, w.film, w.v3, w.lit)

    def in_window(self, what, recording=False):
        """Run it in the window's own thread and wait for it"""
        done, faults = threading.Event(), []

        def run():
            try:
                if self.window.film and not recording:
                    raise ValueError('A video is being recorded. Stop it first.')
                what()
            except ValueError as e:
                faults.append(e)
            finally:
                done.set()
            return False
        GLib.idle_add(run)
        if not done.wait(30):
            raise ValueError('The camera window does not answer')
        if faults:
            raise faults[0]

    def choose(self, n, w, h, fps):
        self.in_window(lambda: self.window.wish(n, w, h, fps))

    def search(self):
        self.in_window(self.window.search)

    def light(self, exposure, gain, auto):
        def set_menus():
            self.window.auto.set_active(auto)
            if not auto:
                self.window.times.set_active(exposure)
                self.window.gains.set_active(gain)
        self.in_window(set_menus, True)

    def turn(self):
        self.in_window(self.window.rotate, True)

    def record(self):
        self.in_window(self.window.recording, True)


class Studio(Stage):
    """Without a window: the camera runs only while somebody looks at the page"""

    def __init__(self):
        super().__init__()
        self.lock = threading.RLock()
        self.cam, self.left, self.judged = None, 0, 0
        self.error, self.cams, self.choice = '', [], None
        self.film, self.lit, self.dark, self.looked = None, (0, 0, False), False, 0
        self.search()

    def search(self):
        with self.lock:
            self.free()
            self.stop()
            self.error = ''
            self.cams = [(dev, name, sizes, special(dev)) for dev, name, sizes in find_cameras()]
            if not self.cams:
                self.error = 'No camera found. Plug it in; it is looked for every few seconds.'
                return
            sizes = self.menu(0)
            small = next((s for s in sizes if s['w'] <= 1280), sizes[0])
            old = self.choice
            if not (old and old[0] < len(self.cams) and any((s['w'], s['h']) == old[1:3] and old[3] in s['speeds'] for s in self.menu(old[0]))):
                self.choice = (0, small['w'], small['h'], max([r for r in small['speeds'] if r <= 60] or small['speeds'][:1]))
            if self.viewers:
                self.start()

    def free(self):
        if self.film:
            raise ValueError('A video is being recorded. Stop it first.')

    def light(self, exposure, gain, auto):
        with self.lock:
            self.lit = (0, 0, True) if auto else (exposure, gain, False)
            if self.cam:
                self.cam.want, self.cam.full = (EXPOSURES[self.lit[0]][1], GAINS[self.lit[1]][1]), auto

    def turn(self):
        self.angle = (self.angle + 90) % 360

    def record(self):
        with self.lock:
            if self.film:
                self.end_film()
            else:
                self.film = start_film(self.cam, self.angle)

    def end_film(self, why=''):
        film, self.film = self.film, None
        if film:
            self.tell(why + finish_film(self.cam, film))

    def menu(self, n):
        """Sizes and speeds of camera n, the same as in the Camera Test window"""
        return offers(*self.cams[n][2:])

    def choose(self, n, w, h, fps):
        with self.lock:
            if not (0 <= n < len(self.cams) and any((s['w'], s['h']) == (w, h) and fps in s['speeds'] for s in self.menu(n))):
                raise ValueError('The camera does not offer this')
            self.free()
            self.stop()
            self.choice, self.error = (n, w, h, fps), ''
            if self.viewers:
                self.start()

    def start(self):
        with self.lock:
            if self.cam or not self.choice or not self.cams:
                return
            n, w, h, fps = self.choice
            dev, _, sizes, special = self.cams[n]
            live, ask = 0, fps
            if special and version3(sizes):
                live, ask = fps, start_speed(w, h, next(s[2] for s in sizes if s[:2] == (w, h)), fps)
            elif special and (w, h) in SPEEDS:
                live, ask = fps, 0
            self.cam = Camera(dev, w, h, live, special, self.arrived, self.failed, ask)
            self.light(*self.lit)
            self.cam.start()

    def stop(self):
        with self.lock:
            self.end_film()
            cam, self.cam, self.picture = self.cam, None, b''
            if cam:
                cam.halt.set()
                cam.join(5)

    def arrived(self, cam, data):
        if cam is not self.cam:
            return
        self.feed(data)
        if cam.own and time.monotonic() - self.judged > 0.15:
            self.judged = time.monotonic()
            loader = GdkPixbuf.PixbufLoader.new_with_type('jpeg')
            loader.connect('size-prepared', lambda x, a, b: x.set_size(160, 120))
            try:
                loader.write(data)
                loader.close()
                cam.brightness(mean(loader.get_pixbuf()))
                if time.monotonic() - self.looked > 1:
                    self.looked, self.dark = time.monotonic(), blank(loader.get_pixbuf())
            except GLib.Error:
                pass

    def failed(self, cam, why):
        with self.lock:
            if cam is self.cam:
                self.stop()
                self.error = 'Camera stopped: %s. Check the cable and close other camera programs.' % why

    def watch(self, come):
        with self.lock:
            self.viewers += 1 if come else -1
            self.left = time.monotonic()
            if come and not self.error:
                self.start()
            elif come and not self.cams:
                self.search()

    def idle(self):
        """Switch the camera off 5 s after the last browser has gone; look again for a missing or stopped camera"""
        n = 0
        while True:
            time.sleep(1)
            n += 1
            with self.lock:
                if self.film and self.film.error:
                    self.end_film()
                elif self.film and shutil.disk_usage(VIDEOS).free < 1e9:
                    self.end_film('The disk is almost full. ')
                if self.error and self.viewers and n % 4 == 0:
                    self.search()
                if self.cam and not self.viewers and time.monotonic() - self.left > 5:
                    self.stop()

    def state(self):
        with self.lock:
            return self.describe([(c[1], self.menu(i)) for i, c in enumerate(self.cams)], self.choice, self.error, self.cam,
                                 hint(self.cam, self.dark) if self.cam else '', self.film,
                                 bool(self.cams and self.choice and self.cams[self.choice[0]][3] and version3(self.cams[self.choice[0]][2])), self.lit)


PAGE = '''<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Camera</title>
<style>
:root{color-scheme:dark;--glass:rgba(22,26,31,.84);--edge:rgba(255,255,255,.1);--key:#323a42;--line:#3d4750;--dim:#b4bec7;--blue:#2f7fe0;--sky:#6cb2ff}
*{box-sizing:border-box}[hidden]{display:none!important}
html,body{height:100%;margin:0;overflow:hidden}
body{background:#0b0d0f;color:#e9ecef;font:14px/1.4 "Noto Sans",system-ui,sans-serif}
#view{position:fixed;inset:0;display:flex;align-items:center;justify-content:center;container-type:size;overflow:hidden;touch-action:none;user-select:none}
#view.near{cursor:grab}#view.near:active{cursor:grabbing}
#pic{width:100%;height:100%;object-fit:contain;-webkit-user-drag:none}
#pic.side{flex:none;width:100cqh;height:100cqw}
#say{position:fixed;inset:0;display:flex;align-items:center;justify-content:center;padding:24px;text-align:center;color:#b9c2ca;font-size:16px;pointer-events:none}
#right{position:fixed;top:14px;right:14px;max-height:calc(100% - 28px);max-width:calc(100% - 28px);display:flex;flex-direction:column;align-items:flex-end;gap:10px;pointer-events:none}
#right>*{pointer-events:auto}
#tools{display:flex;gap:8px}
#panel{width:290px;max-width:100%;min-height:0;overflow-y:auto;display:flex;flex-direction:column;gap:10px;scrollbar-width:none}
.card{background:var(--glass);border:1px solid var(--edge);border-radius:12px;padding:12px;display:flex;flex-direction:column;gap:10px;flex:none}
h2{margin:0;font-size:14px;color:#fff}
.row{display:flex;align-items:center;gap:10px;min-height:24px}.row>span:first-child,.dim{color:var(--dim)}
.row>span:first-child{flex:1}.row.wide>span:first-child{flex:0 0 84px}.row.wide select{flex:1;min-width:0}
button,select{font:inherit;color:#e9ecef;background-color:var(--key);border:1px solid var(--line);border-radius:7px;height:38px}
button{display:inline-flex;align-items:center;justify-content:center;min-width:44px;padding:0 9px;cursor:pointer}
button:hover,select:hover{background-color:var(--line)}button:active{background-color:#48545f}
button.main{background-color:var(--blue);border-color:var(--blue)}button.main:hover{background-color:#4590ec}
button.on{background-color:#d63a3a;border-color:#d63a3a}button.on:hover{background-color:#e24c4c}
select{appearance:none;padding:0 32px 0 14px;cursor:pointer;text-overflow:ellipsis;background-repeat:no-repeat;background-position:right 11px center;background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' fill='none' stroke='%23e9ecef' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M2 4l4 4 4-4'/%3E%3C/svg%3E")}
select:disabled{opacity:.45;cursor:default}
option{background:#242a30}
input.switch{appearance:none;width:42px;height:22px;margin:0;border-radius:12px;background:var(--line);border:1px solid #4a5560;cursor:pointer;position:relative;flex:none}
input.switch::after{content:"";position:absolute;top:-1px;left:-1px;width:22px;height:22px;border-radius:50%;background:#f1f3f5;transition:transform .12s}
input.switch:checked{background:var(--blue);border-color:var(--blue)}input.switch:checked::after{transform:translateX(20px)}
:focus-visible{outline:2px solid var(--sky);outline-offset:1px}
svg{width:22px;height:22px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.zoom{gap:5px}#zoomed{width:68px}
#low{position:fixed;left:14px;bottom:14px;max-width:calc(100% - 28px);display:flex;align-items:center;gap:16px;background:var(--glass);border:1px solid var(--edge);border-radius:20px;padding:6px 18px;font-variant-numeric:tabular-nums;white-space:nowrap;pointer-events:none}
#low #info{overflow:hidden;text-overflow:ellipsis}#fps{font-size:17px;color:var(--sky)}#film{color:#ff7b7b;font-weight:bold}
#note{position:fixed;left:50%;bottom:68px;transform:translateX(-50%);max-width:calc(100% - 28px);width:max-content;background:rgba(20,23,27,.88);border:1px solid var(--line);border-radius:16px;padding:7px 16px;text-align:center;overflow-wrap:anywhere;pointer-events:none}
@media (prefers-reduced-motion:reduce){input.switch::after{transition:none}}
</style></head><body>
<div id="view"><img id="pic" alt="Live picture" draggable="false" hidden></div>
<div id="say">Starting the camera...</div>
<div id="note" role="status" hidden></div>
<div id="low" hidden><span id="film" hidden></span><b id="fps"></b><span id="info" class="dim"></span></div>
<div id="right">
<div id="tools">
<button id="photo" class="main" title="Take photo&#10;Saved in full resolution on this device" aria-label="Take photo"><svg viewBox="0 0 24 24"><path d="M4 7h3l2-3h6l2 3h3a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V8a1 1 0 0 1 1-1z"/><circle cx="12" cy="13" r="3.5"/></svg></button>
<button id="record"><svg viewBox="0 0 24 24" fill="currentColor"><circle id="dot" cx="12" cy="12" r="8" fill="currentColor"/><rect id="square" x="6" y="6" width="12" height="12" rx="1" fill="currentColor"/></svg></button>
<button id="full"><svg viewBox="0 0 24 24"><path id="arrows"/></svg></button>
<button id="hide"><svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M15 4v16"/><path d="M15 5h5v14h-5z" fill="currentColor" stroke="none" opacity=".5"/></svg></button>
</div>
<div id="panel" hidden>
<section class="card"><h2>Camera</h2>
<div class="row"><select id="cam" aria-label="Camera" style="flex:1;min-width:0"></select><button id="find" title="Find camera" aria-label="Find camera"><svg viewBox="0 0 24 24"><path d="M20 12a8 8 0 1 1-2.3-5.7L20 8.5"/><path d="M20 3.5v5h-5"/></svg></button></div>
<label class="row wide"><span>Resolution</span><select id="size" title="A percentage means: only the middle part of the view, like a closer look"></select></label>
<label class="row wide"><span>Speed</span><select id="speed"></select></label></section>
<section class="card" id="hand" hidden><h2>Light</h2>
<label class="row"><span>Full auto</span><input type="checkbox" role="switch" class="switch" id="auto" title="Also slows the pictures down when it is dark"></label>
<label class="row wide"><span>Exposure</span><select id="exposure"></select></label>
<label class="row wide"><span>Gain</span><select id="gain"></select></label></section>
<section class="card"><h2>View</h2>
<div class="row zoom"><span>Zoom</span><button id="less" title="Zoom out&#10;Mouse wheel or two fingers zoom too, dragging moves the picture" aria-label="Zoom out"><svg viewBox="0 0 24 24"><path d="M5 12h14"/></svg></button><button id="zoomed" title="Back to the whole picture">1 x</button><button id="more" title="Zoom in&#10;Mouse wheel or two fingers zoom too, dragging moves the picture" aria-label="Zoom in"><svg viewBox="0 0 24 24"><path d="M5 12h14M12 5v14"/></svg></button></div>
<div class="row"><span id="angle">Rotation</span><button id="turn" title="Turn 90°&#10;Photos and videos are saved turned as well" aria-label="Turn 90°"><svg viewBox="0 0 24 24"><path d="M4 15a8 8 0 0 1 16 0"/><path d="M15.5 12l4.5 4 2.500-5.500"/></svg></button></div>
<label class="row"><span>Mirror</span><input type="checkbox" role="switch" class="switch" id="mirror"></label></section>
<section class="card"><h2>Web page</h2>
<label class="row wide"><span>Send</span><select id="send" title="Fewer pictures need less of the network"><option value="10">10 fps</option><option value="30" selected>30 fps</option><option value="60">60 fps</option><option value="0">all</option></select></label>
<div class="dim" id="viewers"></div></section>
</div></div>
<script>
const $=i=>document.getElementById(i),pic=$('pic'),view=$('view');
let S=null,shown='',server=0,said=-1,quiet=0,wanted=0,timer=0,noteTimer=0,held=0,z=1,tx=0,ty=0;
const post=(p,d)=>fetch(p,{method:'POST',headers:{'Content-Type':'application/json','X-Camera':'1'},body:JSON.stringify(d||{})}).then(async r=>{if(!r.ok)throw Error(await r.text())});
const fill=(s,list)=>s.replaceChildren(...list.map(([v,t])=>new Option(t,v)));
const name=(b,t)=>{b.title=t;b.setAttribute('aria-label',t.split(String.fromCharCode(10))[0])};
function note(t,seconds){if(!seconds&&Date.now()<held)return;if(seconds)held=Date.now()+seconds*1000;$('note').textContent=t;$('note').hidden=!t}
async function act(p,d,wait){ // the menus stay as chosen until the camera has followed
 quiet=Date.now()+(wait||0);try{await post(p,d)}catch(e){quiet=0;shown='';note(e.message,5)}await tell()}

const sizes=()=>S.cameras[+$('cam').value].sizes;
function sizeMenu(){fill($('size'),sizes().map((s,i)=>[i,s.w+' x '+s.h+(s.part<100?'   '+s.part+' %':'')]))}
function speedMenu(want){const r=sizes()[+$('size').value].speeds,ok=r.filter(x=>x<=want);fill($('speed'),r.map(x=>[x,x?x+' fps':'normal']));$('speed').value=ok.length?Math.max(...ok):r[0]}
function choose(){const s=sizes()[+$('size').value];act('/set',{camera:+$('cam').value,w:s.w,h:s.h,fps:+$('speed').value},2000)}
function menus(){
 fill($('cam'),S.cameras.map((c,i)=>[i,c.name]));fill($('exposure'),S.exposures.map((t,i)=>[i,t]));fill($('gain'),S.gains.map((t,i)=>[i,t]));
 for(const i of['cam','size','speed'])$(i).disabled=!S.choice;
 if(S.choice){const[n,w,h,f]=S.choice;$('cam').value=n;sizeMenu();$('size').value=sizes().findIndex(s=>s.w==w&&s.h==h);speedMenu(f);$('speed').value=f;wanted=f}
 else{fill($('size'),[]);fill($('speed'),[])}
 $('hand').hidden=!S.hand;[$('exposure').value,$('gain').value]=S.lit;$('auto').checked=S.lit[2];$('exposure').disabled=$('gain').disabled=S.lit[2]}
$('cam').onchange=()=>{sizeMenu();$('size').value=0;speedMenu(wanted||30);choose()};
$('size').onchange=()=>{speedMenu(wanted||30);choose()};
$('speed').onchange=()=>{wanted=+$('speed').value;choose()};
const light=()=>{const a=$('auto').checked;if(a)$('exposure').value=$('gain').value=0;$('exposure').disabled=$('gain').disabled=a;act('/light',{exposure:+$('exposure').value,gain:+$('gain').value,auto:a},1500)};
$('auto').onchange=$('exposure').onchange=$('gain').onchange=light;
$('find').onclick=()=>{shown='';act('/find').then(play)};
$('turn').onclick=()=>act('/turn');
$('record').onclick=()=>{$('record').disabled=true;act('/record').finally(()=>$('record').disabled=false)};
$('photo').onclick=()=>{if(!S||!S.running){note('No picture to save',3);return}const a=document.createElement('a');a.href='/photo';a.download='';a.click();note('Photo saved on this device',4)};

function place(){ // picture: turned, mirrored, zoomed, moved
 const a=S?S.angle:0,W=view.clientWidth,H=view.clientHeight,side=a%180!=0;
 let w=pic.naturalWidth||16,h=pic.naturalHeight||9;if(side)[w,h]=[h,w];
 const k=Math.min(W/w,H/h)*z,mx=Math.max(0,(w*k-W)/2),my=Math.max(0,(h*k-H)/2);
 tx=Math.max(-mx,Math.min(tx,mx));ty=Math.max(-my,Math.min(ty,my));
 pic.classList.toggle('side',side);view.classList.toggle('near',z>1);
 pic.style.transform=`translate(${tx}px,${ty}px) scale(${$('mirror').checked?-z:z},${z}) rotate(${a}deg)`;
 $('zoomed').textContent=Math.round(z*100)/100+' x';$('angle').textContent='Rotation'+(a?'  '+a+'°':'')}
function zoom(to,x=0,y=0){to=Math.max(1,Math.min(to,10));tx=x-(x-tx)*to/z;ty=y-(y-ty)*to/z;z=to;place()}
function step(d,x,y){const l=S?S.zooms:[1,2,4,8];zoom(d>0?l.find(v=>v>z+.01)||l[l.length-1]:l.slice().reverse().find(v=>v<z-.01)||1,x,y)}
const spot=e=>[e.clientX-view.clientWidth/2,e.clientY-view.clientHeight/2];
let wheel=0;const fingers=new Map();
view.addEventListener('wheel',e=>{e.preventDefault();wheel+=e.deltaMode?e.deltaY*33:e.deltaY;if(Math.abs(wheel)>=50){step(-wheel,...spot(e));wheel=0}},{passive:false});
view.onpointerdown=e=>{if(e.button)return;view.setPointerCapture(e.pointerId);fingers.set(e.pointerId,spot(e))};
view.onpointermove=e=>{const old=fingers.get(e.pointerId);if(!old)return;const now=spot(e);
 if(fingers.size==1){tx+=now[0]-old[0];ty+=now[1]-old[1];place()}
 else if(fingers.size==2){const o=[...fingers].find(([i])=>i!=e.pointerId)[1],far=(a,b)=>Math.hypot(a[0]-b[0],a[1]-b[1]);
  zoom(z*far(now,o)/Math.max(1,far(old,o)),(now[0]+o[0])/2,(now[1]+o[1])/2)}
 fingers.set(e.pointerId,now)};
view.onpointerup=view.onpointercancel=e=>fingers.delete(e.pointerId);
view.ondblclick=()=>zoom(1);
$('less').onclick=()=>step(-1);$('more').onclick=()=>step(1);$('zoomed').onclick=()=>zoom(1);$('mirror').onchange=place;onresize=place;

function screen(){const on=!!document.fullscreenElement;name($('full'),on?'Leave full screen (Esc)':'Full screen');
 $('arrows').setAttribute('d',on?'M14 10l7-7M14 4v6h6M10 14l-7 7M10 20v-6H4':'M14 10l7-7M15 3h6v6M10 14l-7 7M9 21H3v-6')}
$('full').hidden=!document.fullscreenEnabled;document.onfullscreenchange=screen;
$('full').onclick=()=>document.fullscreenElement?document.exitFullscreen():document.documentElement.requestFullscreen();
$('hide').onclick=()=>{const p=$('panel');p.hidden=!p.hidden;name($('hide'),p.hidden?'Show controls':'Hide controls')};

function play(){pic.src='/stream?fps='+$('send').value+'&t='+Date.now()}
$('send').onchange=play;pic.onerror=()=>{clearTimeout(timer);timer=setTimeout(play,2000)};
async function tell(){
 try{const r=await fetch('/state');if(!r.ok)throw 0;S=await r.json();
  if(server&&server!=S.server)play();
  if(server!=S.server){server=S.server;said=S.said[0]}
  else if(S.said[0]!=said){said=S.said[0];note(S.said[1],8)}
  const key=JSON.stringify([S.cameras,S.choice,S.hand,S.lit]);if(key!=shown&&Date.now()>=quiet){shown=key;menus()}
  pic.hidden=$('low').hidden=!S.running;$('say').hidden=S.running;$('say').textContent=S.error||'Starting the camera...';
  $('fps').textContent=S.fps.toFixed(1)+' fps';$('info').textContent=S.info;
  $('film').hidden=!S.film;$('film').textContent=S.film;$('record').classList.toggle('on',!!S.film);
  $('dot').style.display=S.film?'none':'';$('square').style.display=S.film?'':'none';
  name($('record'),S.film?'Stop recording':'Record video'+String.fromCharCode(10)+'Saved in full quality on the camera computer');
  $('viewers').textContent=S.viewers+' watching';note(S.running?S.hint:'');place();
 }catch(e){pic.hidden=$('low').hidden=true;$('say').hidden=false;$('say').textContent='No connection to the camera';note('')}}
screen();name($('hide'),'Show controls');place();play();tell();setInterval(tell,1000);
</script></body></html>'''.encode()


def own_network(address):
    ip = ipaddress.ip_address(address.split('%')[0])
    ip = getattr(ip, 'ipv4_mapped', None) or ip
    return ip.is_private or ip.is_loopback or ip.is_link_local


class Page(BaseHTTPRequestHandler):
    protocol_version, timeout = 'HTTP/1.1', 15

    def log_message(self, *_):
        pass

    def allowed(self):
        """Home network only, and only under this computer's own address (no foreign web page may reach the camera)"""
        host = (urlsplit('//' + self.headers.get('Host', '')).hostname or '').lower()
        try:
            good = own_network(host)
        except ValueError:
            name = socket.gethostname().lower()
            good = host in ('localhost', name, name + '.local', name + '.lan')
        if good and own_network(self.client_address[0]):
            return True
        self.answer(403, b'Only for the home network', 'text/plain')
        return False

    def answer(self, code, body, kind='application/json', **more):
        self.send_response(code)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        for k, v in more.items():
            self.send_header(k.replace('_', '-'), v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self.allowed():
            return
        url = urlsplit(self.path)
        if url.path == '/':
            self.answer(200, PAGE, 'text/html; charset=utf-8')
        elif url.path == '/state':
            self.answer(200, json.dumps(self.server.stage.state()).encode())
        elif url.path == '/photo':
            data = self.server.stage.picture
            if data:
                self.answer(200, turned(data, self.server.stage.angle), 'image/jpeg', Content_Disposition='attachment; filename="camera-%s.jpg"' % time.strftime('%Y-%m-%d_%H-%M-%S'))
            else:
                self.answer(503, b'No picture yet', 'text/plain')
        elif url.path == '/stream':
            try:
                fps = max(0, int(parse_qs(url.query).get('fps', ['30'])[0]))
            except ValueError:
                fps = 30
            self.stream(fps)
        else:
            self.answer(404, b'Not found', 'text/plain')

    def do_POST(self):
        if not self.allowed():
            return
        size = int(self.headers.get('Content-Length') or 0)
        if self.headers.get('X-Camera') != '1' or not 0 <= size <= 1000:
            self.close_connection = True
            self.answer(403, b'Not allowed', 'text/plain')
            return
        body = self.rfile.read(size)
        try:
            if self.path == '/set':
                d = json.loads(body)
                self.server.stage.choose(int(d['camera']), int(d['w']), int(d['h']), int(d['fps']))
            elif self.path == '/light':
                d = json.loads(body)
                e, g = int(d['exposure']), int(d['gain'])
                if not (0 <= e < len(EXPOSURES) and 0 <= g < len(GAINS)):
                    raise ValueError('Not possible')
                self.server.stage.light(e, g, d['auto'] is True)
            elif self.path == '/turn':
                self.server.stage.turn()
            elif self.path == '/record':
                self.server.stage.record()
            elif self.path == '/find':
                self.server.stage.search()
            else:
                self.answer(404, b'Not found', 'text/plain')
                return
            self.answer(200, b'{}')
        except (ValueError, KeyError, TypeError) as e:
            self.answer(400, str(e).encode(), 'text/plain')

    def stream(self, fps):
        """Endless row of pictures. A slow connection skips pictures instead of falling behind."""
        self.close_connection = True
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 300000)
        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.send_response(200)
        self.send_header('Content-Type', 'multipart/x-mixed-replace; boundary=picture')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Connection', 'close')
        self.end_headers()
        stage = self.server.stage
        stage.watch(True)
        try:
            number, due = stage.number, 0
            while True:
                with stage.news:
                    if not stage.news.wait_for(lambda: stage.number != number, 2):
                        if self.gone():
                            return
                        continue
                    number, data = stage.number, stage.picture
                now = time.monotonic()
                if not data or fps and now < due - 0.002:
                    continue
                due = max(due + 1 / fps, now - 1 / fps) if fps else 0
                self.wfile.write(b'--picture\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n' % len(data) + data + b'\r\n')
        except OSError:
            pass                                       # the browser has gone
        finally:
            stage.watch(False)

    def gone(self):
        """True if the browser closed the connection while no pictures were coming"""
        try:
            return bool(select.select([self.connection], [], [], 0)[0]) and self.connection.recv(1, socket.MSG_PEEK) == b''
        except OSError:
            return True


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, stage):
        self.stage, self.open = stage, set()
        super().__init__(('', port), Page)
        threading.Thread(target=self.serve_forever, args=(0.1,), daemon=True).start()

    def process_request(self, connection, address):
        self.open.add(connection)
        super().process_request(connection, address)

    def shutdown_request(self, connection):
        self.open.discard(connection)
        super().shutdown_request(connection)

    def end(self):
        """Free the address and send every browser away; the page then comes back by itself to the next server"""
        self.shutdown()
        self.server_close()
        for connection in self.open.copy():
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def handle_error(self, *_):
        if not isinstance(sys.exc_info()[1], OSError):
            super().handle_error(*_)


def window_open():
    """True while a Camera Test window is open. The name vanishes with its program, even after a crash."""
    with open('/proc/net/unix') as f:
        return any(line.rstrip().endswith('@camera-window') for line in f)


def address():
    """This computer's address in the home network (nothing is sent for this)"""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(('192.168.255.255', 1))
            return s.getsockname()[0]
        except OSError:
            return ''


def web(port):
    """Web page without a window. Steps aside while a window is open, because that one shares its own picture."""
    for s in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, lambda *_: sys.exit(0))
    threading.Thread(target=GLib.MainLoop().run, daemon=True).start()          # delivers "camera stopped" messages
    studio, server = None, None
    try:
        while True:
            if window_open():
                if server:
                    server.end()
                    server = None
                    studio.stop()
                    print('A camera window is open and shows the page now', flush=True)
            elif not server:
                try:
                    if not studio:
                        studio = Studio()
                        threading.Thread(target=studio.idle, daemon=True).start()
                    else:
                        studio.search()
                    server = Server(port, studio)
                    print('Open in the browser:  http://%s:%d' % (address(), port), flush=True)
                except OSError as e:
                    if e.errno != errno.EADDRINUSE:
                        raise
            time.sleep(0.4)
    except KeyboardInterrupt:
        pass
    finally:
        if studio:
            studio.stop()                              # leaves the camera in its normal state


def test(only):
    """Every speed of the special camera for a few seconds, without a window"""
    dev, sizes = next(((d, z) for d, _, z in find_cameras() if special(d)), (None, None))
    if not dev:
        raise SystemExit('The camera was not found')
    folder, faults = os.path.expanduser('~/camera-speeds'), 0
    os.makedirs(folder, exist_ok=True)
    v3 = version3(sizes)
    table = {z[:2]: ([r for r in BETWEEN if r <= max(z[2])], (), None, 0) for z in sizes} if v3 else SPEEDS
    listed = {z[:2]: z[2] for z in sizes}
    print('Firmware version', 3 if v3 else 2, flush=True)
    for (w, h), (full, middle, _, part) in table.items():
        for fps in (*full, *middle):
            if only and only != [w, h, fps][:len(only)]:
                continue
            said, light = [], [0, 0]

            def look(cam, data):
                if time.monotonic() - light[0] < 0.15:
                    return
                loader = GdkPixbuf.PixbufLoader.new_with_type('jpeg')
                loader.connect('size-prepared', lambda x, a, b: x.set_size(160, 120))
                try:
                    loader.write(data)
                    loader.close()
                    light[:] = time.monotonic(), mean(loader.get_pixbuf())
                    cam.brightness(light[1])
                except GLib.Error:
                    pass
            cam = Camera(dev, w, h, fps, True, look, lambda c, why: said.append(why), start_speed(w, h, listed[w, h], fps) if v3 else 0)
            cam.start()
            end = time.monotonic() + 20
            while time.monotonic() < end and not said and (not cam.times or cam.times[-1] - cam.times[0] < 1.9 or cam.count < fps * (4 if cam.own else 3)):
                time.sleep(0.05)
            speed, size = cam.speed(), len(cam.last) // 1024
            with open('%s/%dx%d-%03d.jpg' % (folder, w, h, fps), 'wb') as f:
                f.write(cam.last)
            cam.halt.set()
            cam.join(5)
            ok = abs(speed / fps - 1) < 0.02 and not cam.damaged and not cam.lost and not cam.problem and not said
            faults += not ok
            print('%-5s %4d x %4d  %3d fps wanted  %6.1f measured  %5d pictures  lost %d  damaged %d  %4d KB  light %3d  exposure %4.1f ms gain %.1f%s  %s %s'
                  % ('OK' if ok else 'FAULT', w, h, fps, speed, cam.count, cam.lost, cam.damaged, size, light[1], cam.exposure * 1000, cam.gain,
                     '  closer view' if fps in middle else '', cam.problem, ' '.join(said)), flush=True)
    print('All good' if not faults else '%d with faults' % faults)


if __name__ == '__main__':
    if '--test' in sys.argv:
        test([int(a) for a in sys.argv[2:]])
        raise SystemExit
    if '--web' in sys.argv:
        web(PORT)
        raise SystemExit
    Window()
    Gtk.main()
