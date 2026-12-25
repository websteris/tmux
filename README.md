# tmux transparent animated sixel overlay

Adds `overlay-image` to tmux: render a transparent PNG or sixel image at
absolute screen coordinates, outside any pane, with live terminal content
showing through transparent areas.

## What it does

```
tmux overlay-image [-W cols] [-H rows] set X Y FILE
tmux overlay-image [-W cols] [-H rows] animate X Y FILE
tmux overlay-image clear
```

Options go before `set` or `animate`.

- **X Y**: cell coordinates (column, row) on the terminal screen, counted from 0
- **FILE**: `.png` or a sixel file (`.six`) for `set`, an animated `.gif` for `animate`
- **-W / -H**: size in terminal columns / rows; with only one of them the image keeps its shape
- **Transparent**: alpha < 128 shows live terminal content through
- **Per-frame durations** come from the GIF
- **Flicker-free**: text drawn below the image and the image itself are sent as one
  synchronized update, and tmux does not let the terminal scroll the image away

The image belongs to one attached client (`-t` picks another one) and is gone when that client detaches.

## Apply to tmux

The patch is made for the **tmux 3.8a** release.

```bash
git clone --branch 3.8a https://github.com/tmux/tmux.git tmux-3.8a
cd tmux-3.8a
git am /path/to/patches/overlay-image-tmux-3.8a.patch

sh autogen.sh
./configure --enable-sixel --disable-utf8proc --disable-jemalloc
make
sudo make install
```

The last lines of `configure` must say `SIXEL: on (PNG: yes, GIF: yes)`. If not, it did not find libpng or giflib.
With Homebrew, also give `configure` its folders: `CPPFLAGS=-I/opt/homebrew/include LDFLAGS=-L/opt/homebrew/lib`.

tmux 3.8a can use utf8proc (better character widths on macOS) and jemalloc (less memory). With those libraries installed,
use `--enable-utf8proc` and `--enable-jemalloc` instead.

## Requirements

- To build: autoconf, automake, pkg-config, bison, libevent, ncurses
- giflib 5.x or 6.x (`brew install giflib` or `apt install libgif-dev`) for `animate`
- libpng (`brew install libpng` or `apt install libpng-dev`) for `set` with `.png`
- A terminal with sixel support (Windows Terminal, WezTerm, xterm, mlterm, etc.)
- In `~/.tmux.conf`, if tmux does not detect them itself:
  `set -as terminal-features ',*:sixel:sync'`

## Tests

```bash
python3 tests/test_overlay.py /path/to/tmux-3.8a/tmux
```

They attach to a tmux with its own socket, decode the sixel output and compare it with the images. No packages needed.

## Tools

See [`tools/README.md`](tools/README.md).
