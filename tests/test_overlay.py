#!/usr/bin/env python3
"""Tests for overlay-image. Run: python3 tests/test_overlay.py /path/to/tmux

Plays the part of a terminal: attaches a tmux client to a pty, reads what it
draws and decodes the sixel images. Uses its own socket and no config, so a
tmux you are using is not touched. Python standard library only.
"""

import fcntl
import glob
import os
import pty
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
import zlib

TMUX = "tmux"
COLS, ROWS, CW, CH = 80, 24, 10, 20
IMAGE = re.compile(rb"\x1b\[(\d*)(?:;(\d+))?H(?:\x1b\[[0-9;?]*[a-zA-Z])*(\x1bP[0-9;]*q.*?\x1b\\)", re.S)
RED, GREEN, BLUE, CLEAR = (255, 0, 0, 255), (0, 255, 0, 255), (0, 0, 255, 255), (0, 0, 0, 0)


def png(path, w, h, pixel, kind=6, extra=b""):
    size = {6: 4, 2: 3, 0: 1}[kind]
    raw = b"".join(b"\0" + b"".join(bytes(pixel(x, y)[:size]) for x in range(w)) for y in range(h))
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, kind, 0, 0, 0))
                + extra + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def gif(path, w, h, frames):
    """frames: (delay, disposal, left, top, width, height, colour index); index 3 is transparent"""
    out = b"GIF89a" + struct.pack("<HHBBB", w, h, 0x81, 0, 0)
    out += bytes(RED[:3] + GREEN[:3] + BLUE[:3] + (9, 9, 9))
    for delay, disposal, left, top, fw, fh, index in frames:
        out += b"\x21\xf9\x04" + struct.pack("<BHBB", disposal << 2 | 1, delay, 3, 0)
        out += b"\x2c" + struct.pack("<HHHHB", left, top, fw, fh, 0) + b"\x02"
        bits, n = 0, 0  # a clear code before every pixel keeps codes 3 bits wide
        for code in [c for _ in range(fw * fh) for c in (4, index)] + [5]:
            bits |= code << n
            n += 3
        data = bits.to_bytes((n + 7) // 8, "little")
        for i in range(0, len(data), 255):
            out += bytes([len(data[i:i + 255])]) + data[i:i + 255]
        out += b"\0"
    with open(path, "wb") as f:
        f.write(out + b"\x3b")


def decode(data):
    """Sixel to ({(x, y): (r, g, b)}, P2), colours in percent."""
    head, body = re.match(rb"\x1bP([0-9;]*)q(.*)\x1b\\$", data, re.S).groups()
    colours, pixels, x, y, colour, repeat = {}, {}, 0, 0, 0, 1
    for m in re.finditer(rb'"[0-9;]*|#([0-9;]+)|!(\d+)|([$-])|([?-~])', body):
        if m[1]:
            v = [int(n) for n in m[1].split(b";")]
            colour = v[0]
            if len(v) > 1:
                colours[colour] = tuple(v[2:])
        elif m[2]:
            repeat = int(m[2])
        elif m[3]:
            x, y = 0, y + 6 * (m[3] == b"-")
        elif m[4]:
            for i in range(repeat):
                for bit in range(6):
                    if m[4][0] - 63 >> bit & 1:
                        pixels[x + i, y + bit] = colours[colour]
            x, repeat = x + repeat, 1
    p2 = head.split(b";")
    return pixels, p2[1] if len(p2) > 1 else b""


def scrolls(out):
    """How often this output makes the terminal move lines or characters."""
    n, y, top, bottom = 0, 0, 0, ROWS - 1
    for m in re.finditer(rb"\x1bP.*?\x1b\\|\x1b\[([0-9;?>]*)([@-~])|\x1b[()].|\x1b(.)|([\n\r])|[^\x1b\n\r]", out, re.S):
        if m[2]:
            v = [int(s) if s.isdigit() else 0 for s in m[1].split(b";")] + [0]
            if m[2] == b"H":
                y = max(v[0], 1) - 1
            elif m[2] == b"d":
                y = max(v[0], 1) - 1
            elif m[2] == b"A":
                y -= max(v[0], 1)
            elif m[2] == b"B":
                y += max(v[0], 1)
            elif m[2] == b"r":
                top, bottom, y = max(v[0], 1) - 1, (v[1] or ROWS) - 1, 0
            elif m[2] in b"STLMP@":
                n += 1
        elif m[3] == b"M":
            n, y = (n + 1, y) if y == top else (n, y - 1)
        elif m[4] == b"\n":
            n, y = (n + 1, y) if y == bottom else (n, y + 1)
    return n


class Overlay(unittest.TestCase):
    features = "xterm*:sixel:sync"

    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="ov", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.env = dict(os.environ, TERM="xterm-256color", LC_ALL="en_US.UTF-8", TMUX_TMPDIR=self.dir,
                        HOME=self.dir, ASAN_OPTIONS="detect_leaks=0:log_path=%s/asan" % self.dir)
        self.env.pop("TMUX", None)
        self.tmux("new-session", "-d", "-x", str(COLS), "-y", str(ROWS), "cat")
        self.addCleanup(self.stop)
        self.tmux("set", "-g", "terminal-features", self.features)
        self.tmux("set", "-g", "status", "off")
        self.attach()

    def stop(self):
        alive = self.tmux("ls", check=False).returncode == 0
        self.tmux("kill-server", check=False)
        end = time.time() + 10
        while self.client.poll() is None and time.time() < end:
            self.read(0.1)  # it cannot exit before its output is read
        self.client.kill()
        self.client.wait()
        os.close(self.fd)
        reports = []
        for path in glob.glob(self.dir + "/asan*"):
            with open(path) as f:
                reports.append(f.read()[:3000])
        self.assertEqual(reports, [])
        self.assertTrue(alive, "the server is gone")

    def tmux(self, *args, check=True):
        r = subprocess.run([TMUX, "-f", "/dev/null", *args], env=self.env, cwd=self.dir,
                           capture_output=True, text=True, timeout=20)
        if check:
            self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def attach(self):
        self.fd, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, COLS * CW, ROWS * CH))
        self.client = subprocess.Popen([TMUX, "attach"], env=self.env, stdin=slave, stdout=slave, stderr=slave,
                                       start_new_session=True)
        os.close(slave)
        self.read()

    def read(self, quiet=0.4, limit=3.0):
        """Everything the client writes until it is quiet."""
        out, end = b"", time.time() + limit
        while time.time() < end and select.select([self.fd], [], [], quiet)[0]:
            try:
                out += os.read(self.fd, 65536)
            except OSError:
                break
        return out

    def images(self, out):
        """[(column, row, pixels, P2)], counted from 0"""
        return [(int(m[2] or 1) - 1, int(m[1] or 1) - 1, *decode(m[3])) for m in IMAGE.finditer(out)]

    def overlay(self, *args):
        self.read(0.2)
        self.tmux("overlay-image", *map(str, args))
        return self.images(self.read())

    def file(self, name):
        return os.path.join(self.dir, name)

    def test_png_pixels_and_position(self):
        # left half red, right half green, a transparent block in the corner
        shape = lambda x, y: CLEAR if x < 5 and y < 7 else RED if x < 15 else GREEN
        png(self.file("a.png"), 30, 40, shape)
        (x, y, pixels, p2), = self.overlay("set", 12, 5, "a.png")
        self.assertEqual((x, y, p2), (12, 5, b"1"))
        for px in range(30):
            for py in range(40):
                want = {CLEAR: None, RED: (100, 0, 0), GREEN: (0, 100, 0)}[shape(px, py)]
                self.assertEqual(pixels.get((px, py)), want, (px, py))
        self.assertEqual(len(pixels), 30 * 40 - 35)

    def test_other_png_kinds(self):
        png(self.file("rgb.png"), 10, 20, lambda x, y: BLUE, kind=2)
        self.assertEqual(set(self.overlay("set", 0, 0, "rgb.png")[-1][2].values()), {(0, 0, 100)})
        png(self.file("grey.png"), 10, 20, lambda x, y: (255,) if x else (0,), kind=0)
        self.assertEqual(set(self.overlay("set", 0, 0, "grey.png")[-1][2].values()), {(0, 0, 0), (100, 100, 100)})

    def test_many_colours(self):
        png(self.file("a.png"), 160, 160, lambda x, y: (x, y, (x + y) // 2, 255))
        pixels = self.overlay("set", 0, 0, "a.png")[-1][2]
        self.assertEqual(len(pixels), 160 * 160)
        worst = max(abs(c * 2.55 - v) for (x, y), p in pixels.items() for c, v in zip(p, (x, y, (x + y) // 2)))
        self.assertLess(worst, 40)

    def test_size_in_cells(self):
        png(self.file("a.png"), 100, 50, lambda x, y: RED)
        size = lambda image: tuple(max(c) + 1 for c in zip(*image[2]))
        self.assertEqual(size(self.overlay("-W", 4, "set", 0, 0, "a.png")[-1]), (40, 20))
        self.assertEqual(size(self.overlay("-H", 2, "set", 0, 0, "a.png")[-1]), (80, 40))
        self.assertEqual(size(self.overlay("-W", 3, "-H", 3, "set", 0, 0, "a.png")[-1]), (30, 60))

    def test_cut_off_at_the_edge(self):
        png(self.file("a.png"), 100, 100, lambda x, y: RED)
        (x, y, pixels, _), = self.overlay("set", 77, 22, "a.png")
        self.assertEqual((x, y, max(p[0] for p in pixels), max(p[1] for p in pixels)), (77, 22, 29, 39))
        self.assertEqual(self.overlay("set", 200, 200, "a.png"), [])

    def test_drawn_again_after_output_below_it(self):
        png(self.file("a.png"), 30, 40, lambda x, y: RED)
        self.overlay("set", 0, 0, "a.png")
        os.write(self.fd, b"hello")
        out = self.read()
        self.assertGreater(len(self.images(out)), 0)
        # Text and image are in one synchronized update.
        last = out.index(b"\x1bP")
        self.assertGreater(out.rfind(b"\x1b[?2026h", 0, last), out.rfind(b"\x1b[?2026l", 0, last))
        self.assertLess(out.rfind(b"\x1b[?2026h", 0, last), out.rfind(b"o", 0, last))

    def test_not_drawn_for_output_elsewhere(self):
        png(self.file("a.png"), 30, 40, lambda x, y: RED)
        self.tmux("split-window", "-v", "cat")
        self.overlay("set", 0, 0, "a.png")
        os.write(self.fd, b"first")  # tmux also redraws the border once
        self.read()
        os.write(self.fd, b"hello")
        out = self.read()
        self.assertIn(b"h", out)
        self.assertEqual(self.images(out), [])

    def test_image_is_not_scrolled_away(self):
        def output():
            out = b""
            for i in range(40):
                os.write(self.fd, b"line %d\n" % i)
                out += self.read(0.05)
            return out + self.read()
        self.assertGreater(scrolls(output()), 0)  # without an image tmux does scroll
        png(self.file("a.png"), 30, 40, lambda x, y: RED)
        self.overlay("set", 0, 0, "a.png")
        out = output()
        self.assertEqual(scrolls(out), 0)
        self.assertGreater(len(self.images(out)), 0)

    def test_sixel_file(self):
        with open(self.file("a.six"), "wb") as f:
            f.write(b"\x1bP0;1;0q\"1;1;4;6#1;2;100;0;0#1!4~\x1b\\\n")
        (_, _, pixels, p2), = self.overlay("set", 1, 1, "a.six")
        self.assertEqual((len(pixels), set(pixels.values()), p2), (24, {(100, 0, 0)}, b"1"))

    def test_animation_frames(self):
        # red everywhere; a green square, then removed (3: restore); a blue one, then cleared (2); a new dot
        gif(self.file("a.gif"), 10, 20, [(20, 1, 0, 0, 10, 20, 0), (20, 3, 0, 0, 5, 5, 1),
                                         (20, 2, 5, 0, 5, 5, 2), (20, 1, 0, 19, 1, 1, 1)])
        self.read(0.2)
        self.tmux("overlay-image", "animate", "2", "3", "a.gif")
        seen = [i for i in self.images(self.read(limit=2.5))]
        self.assertTrue(all(i[:2] == (2, 3) for i in seen))
        order = []
        for _, _, p, _ in seen:
            f = (p.get((0, 0)), p.get((9, 0)), p.get((0, 19)))
            if not order or order[-1] != f:
                order.append(f)
        R, G, B = (100, 0, 0), (0, 100, 0), (0, 0, 100)
        self.assertEqual(order[:5], [(R, R, R), (G, R, R), (R, B, R), (R, None, G), (R, R, R)])
        self.tmux("overlay-image", "clear")
        self.read()
        self.assertEqual(self.images(self.read(limit=1)), [])

    def test_empty_frame(self):
        gif(self.file("a.gif"), 10, 20, [(20, 2, 0, 0, 10, 20, 0), (20, 2, 0, 0, 10, 20, 3)])
        self.read(0.2)
        self.tmux("overlay-image", "animate", "0", "0", "a.gif")
        self.assertGreater(len([i for i in self.images(self.read(limit=2)) if i[2]]), 1)
        png(self.file("a.png"), 10, 20, lambda x, y: CLEAR)
        self.assertEqual([i for i in self.overlay("set", 0, 0, "a.png") if i[2]], [])

    def test_example_gif(self):
        example = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools", "thinking.gif")
        self.read(0.2)
        self.tmux("overlay-image", "-W", "10", "animate", "0", "0", example)
        self.assertGreater(len(self.images(self.read(limit=2))), 3)

    def test_client_goes_away_during_animation(self):
        gif(self.file("a.gif"), 10, 20, [(2, 1, 0, 0, 10, 20, 0), (2, 1, 0, 0, 5, 5, 1)])
        self.tmux("overlay-image", "animate", "0", "0", "a.gif")
        self.read(limit=0.5)
        self.client.kill()
        self.client.wait()
        os.close(self.fd)
        time.sleep(0.5)  # a timer that is still running would now use freed memory
        self.attach()
        self.assertEqual(self.images(self.read(limit=0.5)), [])

    def test_clear_and_popup(self):
        png(self.file("a.png"), 30, 40, lambda x, y: RED)
        self.overlay("set", 0, 0, "a.png")
        popup = subprocess.Popen([TMUX, "display-popup", "-E", "sleep 0.5"], env=self.env,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertGreater(len(self.images(self.read(0.8))), 0)
        popup.wait(5)
        self.assertEqual(self.overlay("clear"), [])
        self.assertEqual(self.overlay("clear"), [])
        os.write(self.fd, b"x")
        self.assertEqual(self.images(self.read()), [])

    def test_errors(self):
        png(self.file("a.png"), 3, 3, lambda x, y: RED)
        png(self.file("wide.png"), 9000, 1, lambda x, y: RED)
        gif(self.file("a.gif"), 10, 20, [(2, 1, 0, 0, 10, 20, 0)])
        with open(self.file("a.png"), "rb") as f, open(self.file("a.gif"), "rb") as g:
            whole, moving = f.read(), g.read()
        for name, data in (("cut.png", whole[:50]), ("text.png", b"hello"), ("empty.png", b""), ("empty.six", b""),
                           ("text.six", b"hello"), ("cut.gif", moving[:40]),
                           ("open.six", b"\x1bP0;1"), ("esc.six", b"\x1b\\")):
            with open(self.file(name), "wb") as f:
                f.write(data)
        os.mkfifo(self.file("pipe"))
        for args, message in (
                (["set", "0", "0", "cut.png"], "not a valid PNG"), (["set", "0", "0", "text.png"], "not a valid PNG"),
                (["set", "0", "0", "empty.png"], "not a valid PNG"), (["set", "0", "0", "wide.png"], "PNG"),
                (["set", "0", "0", "empty.six"], "not a valid sixel"), (["set", "0", "0", "text.six"], "not a valid sixel"),
                (["set", "0", "0", "open.six"], "not a valid sixel"), (["set", "0", "0", "esc.six"], "not a valid sixel"),
                (["animate", "0", "0", "cut.gif"], "not a valid GIF"), (["animate", "0", "0", "a.png"], "not a valid GIF"),
                (["set", "0", "0", "pipe"], "not a regular file"), (["set", "0", "0", "none.png"], "No such file"),
                (["-W", "5000", "set", "0", "0", "a.png"], "too large"), (["-W", "0", "set", "0", "0", "a.png"], "width"),
                (["set", "x", "0", "a.png"], "x invalid"), (["set", "0", "-1", "a.png"], "y too small"),
                (["set", "0", "0"], "needs x, y and file"), (["frob"], "unknown action")):
            with self.subTest(args=args):
                r = self.tmux("overlay-image", *args, check=False)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(message, r.stderr)


class NoSixel(Overlay):
    features = "xterm*:sync"

    def test_refused(self):
        png(self.file("a.png"), 3, 3, lambda x, y: RED)
        r = self.tmux("overlay-image", "set", "0", "0", "a.png", check=False)
        self.assertIn("does not support sixel", r.stderr)


for name in dir(Overlay):  # only its own test
    if name.startswith("test_"):
        setattr(NoSixel, name, None)

if __name__ == "__main__":
    if len(sys.argv) > 1 and "/" in sys.argv[1]:
        TMUX = os.path.abspath(sys.argv.pop(1))
    unittest.main()
