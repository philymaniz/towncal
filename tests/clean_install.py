# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""The installation test of a release, for a system without towncal (CONTRIBUTING.md says when it runs):

    python3 tests/clean_install.py                 installs the folder that this file is in
    python3 tests/clean_install.py ARCHIVE         installs an archive: a file or the address of a release
    python3 tests/clean_install.py --command PATH  installs nothing and tries the towncal at PATH

It installs with pip into a new virtual environment, as the README says, asks for the version, and runs each config of
examples/ twice with a web server on this computer in place of the websites. Everything is in a temporary folder, which
is removed at the end. pip reads from the internet, nothing else does. The first thing that is wrong ends it with an
error.
"""
import argparse
import os
import re
import subprocess
import sys
import tempfile

from fake_machines import Town
from test_examples import EXAMPLES, NAMES, ROOT, plain, read
from test_towncal import es


def call(*command, **kw):
    """The output of a command; when it fails, what it said is shown, and that is the end."""
    done = subprocess.run(command, capture_output=True, text=True, **kw)
    if done.returncode:
        sys.exit("WRONG: exit code %d of %s\n%s%s" % (done.returncode, " ".join(command), done.stdout, done.stderr))
    return done.stdout


def install(package, folder):
    """Install as in the quick start of the README; returns the installed command."""
    venv = os.path.join(folder, "venv")
    call(sys.executable, "-m", "venv", venv)
    call(os.path.join(venv, "bin", "pip"), "install", "--quiet", package)
    return os.path.join(venv, "bin", "towncal")


def check(ok, text):
    """Say what was looked at, and stop when it is wrong."""
    print("%s: %s" % ("ok" if ok else "WRONG", text), flush=True)
    if not ok:
        sys.exit(1)


def walk(command, folder):
    """Try an installed towncal (a list: the program and what comes before its options) in an empty folder."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "TOWNCAL", "XDG_"))} | {"HOME": folder}
    version = call(*command, "--version", env=env, cwd=folder).strip()
    check(version.split()[-1] == es.VERSION, "the version is %s, this folder has %s" % (version, es.VERSION))
    os.mkdir(os.path.join(folder, "towncal-example"))
    with Town() as town:
        for name in NAMES:
            want = plain(read(EXAMPLES, "expected", name + ".ics"))
            # another port, so that nothing is in the way, and no pause between two requests to this computer
            text = read(EXAMPLES, name + ".toml").decode().replace("http://127.0.0.1:8000", town.url)
            config = os.path.join(folder, name + ".toml")
            with open(config, "w", encoding="utf-8") as f:
                f.write(text.replace("[global]\n", "[global]\nmin_delay = 0\n"))
            for words in ("%d events added, 0 changed, 0 as before." % want.count("BEGIN:VEVENT"),
                          "0 events added, 0 changed, %d as before." % want.count("BEGIN:VEVENT")):
                out = call(*command, "--config", config, "run", env=env, cwd=folder)
                check(words in out, "%s: %s" % (name, words))
            got = plain(read(folder, "towncal-example", name + ".ics"))
            got = same(got).replace(town.url, "http://127.0.0.1:8000")
            check(got == same(want), "%s: the calendar is the one in examples/expected" % name)


def same(calendar):
    """A calendar without line folds and hashes, which depend on the port."""
    return re.sub(r"(?m)^X-EVENT-SYNC-HASH:.*\n", "", calendar.replace("\r\n ", ""))


def main():
    """The command line."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("package", nargs="?", default=ROOT, help="what pip installs (default: this folder)")
    parser.add_argument("--command", help="try this installed towncal and install nothing")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        command = os.path.abspath(args.command) if args.command else install(args.package, folder)
        walk([command], folder)
    print("towncal installs and runs")


if __name__ == "__main__":
    main()
