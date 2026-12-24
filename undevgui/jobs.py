"""Run long operations off the GUI thread (booting, serving, building), like supern0va's jobs."""
import traceback
from PySide6.QtCore import QThread, Signal, Qt
from PySide6.QtWidgets import QProgressDialog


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
    job.start()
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
    job.start()
    return job
