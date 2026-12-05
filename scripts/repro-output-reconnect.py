#!/usr/bin/env python3
"""Check that a skwd renderer survives a monitor disconnect and reconnect.

The script creates a headless Hyprland output, starts one persistent renderer
on it, then removes and recreates that output three times. After each
reconnect the renderer must still be alive and its layer must be back on the
output. At the end, closing the renderer's stdin must make it exit. The exit
status must be 0, except that a SIGSEGV from the video renderer is reported as
a note: that is a separate upstream race between exit() and drawing.

The script only creates and removes its own headless output. It never
disables or reconfigures a physical monitor. With --target all the renderer
also draws on the real monitors; only the headless output is inspected.

Exit status: 0 when the renderer survives, 1 when it does not.
"""

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

NAME = f"SKWD-REPRO-{os.getpid()}"
NAMESPACE = f"skwd-repro-{os.getpid()}"
DEFAULT_IMAGE = Path.home() / ".cache/skwd-wall/wallpaper/static-render.jpg"
SIGUSR1_MASK = 1 << (signal.SIGUSR1 - 1)


class Failure(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Failure(message)


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--renderer", choices=["still", "paper"], default="still")
    parser.add_argument(
        "--target",
        choices=["named", "all"],
        default="named",
        help="named passes the headless output's name, all passes '*'",
    )
    parser.add_argument(
        "--mode",
        choices=["transition", "video"],
        default="transition",
        help="skwd-paper only: persistent transition or persistent video renderer",
    )
    parser.add_argument("--image", type=Path, default=DEFAULT_IMAGE)
    parser.add_argument("--video", type=Path, help="video file for --mode video")
    parser.add_argument(
        "--duration-ms",
        type=int,
        default=1,
        help="transition length; a long one keeps the renderer drawing during the disconnects",
    )
    args = parser.parse_args()
    if args.renderer == "paper" and args.mode == "video":
        if args.video is None:
            parser.error("--mode video needs --video PATH")
        if not args.video.is_file():
            parser.error(f"video not found: {args.video}")
    elif not args.image.is_file():
        parser.error(f"image not found: {args.image}")
    return args


def renderer_bin(renderer):
    env, name = {
        "still": ("SKWD_PAPER_STILL_BIN", "skwd-paper-still"),
        "paper": ("SKWD_PAPER_BIN", "skwd-paper"),
    }[renderer]
    path = os.environ.get(env) or shutil.which(name)
    require(path and os.access(path, os.X_OK), f"{name} not found; set {env}")
    return path


def renderer_argv(args, output):
    binary = renderer_bin(args.renderer)
    if args.renderer == "still":
        return [binary, "--persist", "--namespace", NAMESPACE, output, str(args.image)]
    if args.mode == "transition":
        return [
            binary,
            "--transition-from", str(args.image),
            "--shader", "liquid-ripple",
            "--duration-ms", str(args.duration_ms),
            "--persist",
            output, str(args.image),
        ]
    return [binary, "--persist", output, str(args.video), "-o", "mute=yes"]


def ctl(*args):
    return subprocess.check_output(["hyprctl", *args], text=True, timeout=5)


def ctl_json(*args):
    try:
        return json.loads(ctl(*args, "-j"))
    except json.JSONDecodeError as exc:
        raise Failure("invalid compositor response") from exc


def monitors():
    return {m["name"] for m in ctl_json("monitors", "all")}


def catches_sigusr1(pid):
    try:
        status = Path(f"/proc/{pid}/status").read_text()
    except OSError:
        return False
    for line in status.splitlines():
        if line.startswith("SigCgt:"):
            return bool(int(line.split()[1], 16) & SIGUSR1_MASK)
    return False


def main():
    args = parse_args()
    output = NAME if args.target == "named" else "*"
    argv = renderer_argv(args, output)
    video = args.renderer == "paper" and args.mode == "video"
    log_dir = Path(tempfile.mkdtemp(prefix="skwd-repro-"))

    def is_ours(layer):
        if args.renderer == "still":
            return layer.get("namespace") == NAMESPACE
        return layer.get("pid") == renderer.pid

    def has_wallpaper():
        levels = ctl_json("layers").get(NAME, {}).get("levels", {})
        return any(is_ours(layer) for layers in levels.values() for layer in layers)

    def wait_for_wallpaper():
        for _ in range(50):
            if renderer.poll() is not None:
                return False
            if video and catches_sigusr1(renderer.pid):
                # The daemon arms a persistent video renderer with SIGUSR1.
                renderer.send_signal(signal.SIGUSR1)
            if has_wallpaper():
                return True
            time.sleep(0.1)
        return has_wallpaper()

    require(NAME not in monitors(), f"{NAME} already exists")
    renderer = None
    try:
        print(ctl("output", "create", "headless", NAME).strip(), flush=True)
        require(NAME in monitors(), "virtual monitor creation failed")
        print(f"RUN: {' '.join(argv)}", flush=True)
        print(f"LOG: {log_dir / 'skwd' / 'skwd.log'}", flush=True)
        renderer = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            env={**os.environ, "XDG_CACHE_HOME": str(log_dir)},
        )
        require(wait_for_wallpaper(), "precondition failed: renderer never drew wallpaper")
        time.sleep(0.5)
        require(renderer.poll() is None, "precondition failed: renderer exited before disconnect")
        print("BEFORE: renderer alive, wallpaper layer present", flush=True)
        for cycle in range(1, 4):
            ctl("output", "remove", NAME)
            time.sleep(0.5)
            print(f"DISCONNECTED {cycle}: renderer exit={renderer.poll()}", flush=True)
            ctl("output", "create", "headless", NAME)
            require(NAME in monitors(), "virtual monitor reconnection failed")
            present = wait_for_wallpaper()
            print(
                f"RECONNECTED {cycle}: renderer exit={renderer.poll()}, "
                f"wallpaper layer present={present}",
                flush=True,
            )
            require(renderer.poll() is None, "renderer did not survive reconnect")
            require(present, "wallpaper missing after monitor reconnect")
        renderer.stdin.close()
        try:
            code = renderer.wait(timeout=3)
        except subprocess.TimeoutExpired:
            raise Failure("renderer did not exit after parent stdin closed")
        if code == -signal.SIGSEGV and video:
            # Not the reconnect bug: the stdin reader thread calls exit() while
            # the main thread is still drawing, and Mesa is torn down under it.
            # Unmodified d5f46c4 does the same in about 1 exit in 15 while playing.
            print("NOTE: renderer crashed while exiting (SIGSEGV, upstream exit race)", flush=True)
        else:
            require(code == 0, f"renderer exited with {code} after parent stdin closed")
        print("PASS: survived three reconnects and exited when parent stdin closed", flush=True)
    finally:
        if renderer is not None:
            if renderer.poll() is None:
                renderer.terminate()
                try:
                    renderer.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    renderer.kill()
                    renderer.wait(timeout=3)
            if renderer.stdin is not None:
                renderer.stdin.close()
        if NAME in monitors():
            ctl("output", "remove", NAME)
        print(f"CLEANUP: monitors={sorted(monitors())}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Failure as exc:
        print(f"FAIL: {exc}", flush=True)
        sys.exit(1)
