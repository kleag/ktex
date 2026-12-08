"""Watch mode: rebuild whenever a source file of the document changes.

The files to watch are the ones the last build actually read: the INPUT
lines of the <job>.fls written by -recorder (the idea comes from latexmk),
restricted to the source tree, plus the bibliography databases, which Biber
and BibTeX read outside TeX (from the .bcf, or \\bibdata in the .aux), even
outside the source tree.
The files are polled: a few hundred stat() calls per second cost nothing,
work everywhere, and survive editors that save by renaming a new file over
the old one.
A change made while a build runs cancels it (the running LaTeX, Biber or
BibTeX is terminated) and starts a new one.
"""

import os
import re
import threading
import time

from .build import BuildCancelled
from .i18n import _

RE_BCF_DATASOURCE = re.compile(r"<bcf:datasource[^>]*>([^<]+)</bcf:datasource>")
RE_BIBDATA = re.compile(r"\\bibdata\{([^}]*)\}")
RE_BIBSTYLE = re.compile(r"\\bibstyle\{([^}]*)\}")


def _inside(path, d):
    return os.path.commonpath([path, d]) == d


def dependencies(t):
    """Absolute paths of the source files read by the last build of target t."""
    # Real paths: the PWD line of the .fls has symbolic links resolved
    root = os.path.realpath(t.root)
    bdir = os.path.realpath(t.build_path)
    jobpath = os.path.join(bdir, t.job)
    inputs, outputs = set(), set()
    try:
        with open(jobpath + ".fls", encoding="utf-8", errors="replace") as f:
            pwd = root
            for line in f:
                kind, _sep, path = line.rstrip("\n").partition(" ")
                if kind == "PWD":
                    pwd = path
                elif kind in ("INPUT", "OUTPUT"):
                    p = os.path.realpath(os.path.join(pwd, path))
                    (inputs if kind == "INPUT" else outputs).add(p)
    except OSError:
        pass
    bibs = []
    try:
        with open(jobpath + ".bcf", encoding="utf-8", errors="replace") as f:
            bibs += RE_BCF_DATASOURCE.findall(f.read())
    except OSError:
        pass
    try:
        with open(jobpath + ".aux", encoding="utf-8", errors="replace") as f:
            aux = f.read()
        for m in RE_BIBDATA.finditer(aux):
            bibs += [b.strip() + ".bib" for b in m.group(1).split(",") if b.strip()]
        bibs += [m.group(1).strip() + ".bst" for m in RE_BIBSTYLE.finditer(aux)]
    except OSError:
        pass
    # Outside the sources, only the bibliography databases named by the
    # document are watched: other files come from the TeX distribution
    bibs = {os.path.realpath(os.path.join(root, os.path.expanduser(b))) for b in bibs}
    main = os.path.realpath(os.path.join(root, t.main))
    inputs.add(main)
    # Never watch what the build writes, or each build would trigger the next
    pdf = os.path.realpath(os.path.join(root, t.pdf))
    # (in place, <job>.bbl is written by BibTeX, not recorded in the .fls)
    generated = outputs | {pdf, os.path.splitext(pdf)[0] + ".synctex.gz",
                           os.path.realpath(os.path.join(root, t.log("errors")))}
    return sorted(p for p in {p for p in inputs if _inside(p, root)} | bibs
                  if not (t.out_of_source and _inside(p, bdir))
                  and p not in generated and os.path.isfile(p)
                  and (p == main or not p.startswith(jobpath + ".")))


def snapshot(paths):
    """{path: (mtime, size, inode)}, None for a file that disappeared."""
    out = {}
    for p in paths:
        try:
            st = os.stat(p)
            out[p] = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            out[p] = None
    return out


def changed(before, after):
    return sorted(p for p, v in after.items() if before.get(p, v) != v)


def _poll(paths, before, interval, cancel, stop, found):
    """Set cancel, with the changed files in found, as soon as one of paths
    differs from the snapshot before (run in a thread until stop is set)."""
    while not stop.wait(interval):
        diff = changed(before, snapshot(paths))
        if diff:
            found[:] = diff
            cancel.set()
            return


def _settle(paths, settle, sleep):
    """Wait until the editor has finished writing."""
    prev = snapshot(paths)
    while True:
        sleep(settle)
        cur = snapshot(paths)
        if cur == prev:
            return
        prev = cur


def watch(t, build_fn, interval=0.5, settle=0.3, sleep=time.sleep, max_builds=None):
    """Build t with build_fn(t, cancel), then rebuild each time one of its
    source files changes, until Ctrl-C (or max_builds builds, for the tests).
    A change during a build sets the threading.Event cancel: build_fn then
    raises BuildCancelled and the build starts over.
    Return the exit status of the last completed build."""
    status = 0
    builds = 0
    root = os.path.realpath(t.root)

    def names(paths):
        return ", ".join(os.path.relpath(p, root) for p in paths)

    try:
        while True:
            # Files as they were when the build started: an edit made while
            # it runs cancels it, or triggers another build right after it
            deps = dependencies(t)
            before = snapshot(deps)
            cancel, stop, found = threading.Event(), threading.Event(), []
            poller = threading.Thread(target=_poll, args=(deps, before, interval, cancel, stop, found),
                                      daemon=True)
            poller.start()
            try:
                status = build_fn(t, cancel)
                cancelled = False
            except BuildCancelled:
                cancelled = True
            finally:
                stop.set()
                poller.join()
            builds += 1
            if max_builds is not None and builds >= max_builds:
                return status
            if cancelled:
                print("ktex: " + _("{files} changed, build cancelled, restarting", files=names(found)),
                      flush=True)
                _settle(deps, settle, sleep)
                continue
            deps = dependencies(t)
            # Files that this build read for the first time: from now on
            current = snapshot(deps)
            seen = {p: before.get(p, current[p]) for p in deps}
            print("ktex: " + _("watching {n} file(s) (Ctrl-C to stop)", n=len(deps)), flush=True)
            while True:
                diff = changed(seen, snapshot(deps))
                if diff:
                    break
                sleep(interval)
            _settle(deps, settle, sleep)
            print("ktex: " + _("{files} changed, rebuilding", files=names(diff)), flush=True)
    except KeyboardInterrupt:
        print(flush=True)
        return status
