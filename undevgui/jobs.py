"""Run long operations off the GUI thread (booting, serving, building), like supern0va's jobs."""
import os, sys, time, traceback
from PySide6.QtCore import QThread, Signal, Qt
from PySide6.QtWidgets import QProgressDialog

_live = set()          # every thread started through here (and the Debug page's reader) until it ends


def track(thread):
    """Remember a QThread until it finishes, so shutdown() can wait for it."""
    _live.add(thread)
    thread.finished.connect(lambda: _live.discard(thread))
    return thread


def shutdown(code, wait_s=3.0):
    """After the window closes: ask running threads to stop and give them wait_s seconds.
    One that's still in a USB call or a folder scan then is left running and the process
    ends without destroying it, because Qt aborts if a QThread is destroyed while it runs."""
    end = time.monotonic() + wait_s
    for t in list(_live):
        if hasattr(t, "cancel"):
            t.cancel = True
        if isinstance(getattr(t, "stop", None), bool):
            t.stop = True
    for t in list(_live):
        t.wait(max(0, int((end - time.monotonic()) * 1000)))
    if any(t.isRunning() for t in _live):
        sys.stdout.flush(); sys.stderr.flush()
        os._exit(code or 0)
    return code


class Job(QThread):
    progress = Signal(object, object, str)     # done, total, label
    message = Signal(str)
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, fn):
        super().__init__()
        self.fn, self.cancel = fn, False

    def log(self, text):
        self.message.emit(str(text))

    def run(self):
        try:
            self.done.emit(self.fn(self))
        except BaseException as e:             # backend code may raise SystemExit
            msg = str(e) or e.__class__.__name__
            if not isinstance(e, (SystemExit, KeyboardInterrupt)) and e.__class__.__name__ not in (
                    "BuildError", "DlfError", "MasterError", "RvmLocked", "ValueError"):
                msg += "\n" + traceback.format_exc(limit=4)
            self.failed.emit(msg)


def background(win, fn, on_done=None, on_fail=None, log=True, progress=None):
    """Start fn(job) in a thread without a dialog. Returns the Job.
    progress: slot for job.progress.emit(a, b, text) from the thread."""
    job = Job(fn)
    if progress:
        job.progress.connect(progress)
    if log:
        job.message.connect(win.log)
    if on_done:
        job.done.connect(on_done)
    job.failed.connect(on_fail or (lambda e: win.log("[error] " + e)))
    win._jobs = getattr(win, "_jobs", set()); win._jobs.add(job)
    job.finished.connect(lambda: win._jobs.discard(job))
    track(job).start()
    return job


def run_job(win, title, fn, on_done=None):
    """fn(job) runs in a thread with a modal progress dialog (job.progress.emit(done, total, label))."""
    if getattr(win, "busy_job", False):
        win.log("[busy] another long operation is running")
        return None
    dlg = QProgressDialog(title, "Cancel", 0, 1000, win)
    dlg.setWindowTitle(title); dlg.setWindowModality(Qt.WindowModal); dlg.setMinimumDuration(0)
    dlg.setAutoClose(False); dlg.setAutoReset(False)
    job = Job(fn)
    win.busy_job = True

    def prog(done, total, label):
        dlg.setValue(int(done * 1000 / total) if total else 0)
        dlg.setLabelText("%s: %.1f / %.1f MB" % (label, done / 1e6, total / 1e6))

    def finish(result=None, error=None):
        win.busy_job = False
        dlg.close()
        if error:
            win.log("[error] %s: %s" % (title, error))
            win.alert(title, error.split("\n")[0])
        elif on_done:
            on_done(result)

    job.progress.connect(prog)
    job.message.connect(win.log)
    job.done.connect(lambda r: finish(r))
    job.failed.connect(lambda e: finish(error=e))
    dlg.canceled.connect(lambda: setattr(job, "cancel", True))
    win._jobs = getattr(win, "_jobs", set()); win._jobs.add(job)
    job.finished.connect(lambda: win._jobs.discard(job))
    track(job).start()
    return job
