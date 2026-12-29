import json
import sys
import time


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def emit_line(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def log(message, quiet=False):
    if not quiet:
        print(message, file=sys.stderr)


class Progress:
    def __init__(self, quiet=False):
        self.quiet = quiet
        self.tty = sys.stderr.isatty()
        self.values = {}
        self.last_emit = 0.0
        self.finished = False

    def update(self, key, percent):
        self.values[key] = int(percent)
        if self.quiet:
            return
        now = time.monotonic()
        if now - self.last_emit < 0.3:
            return
        self.last_emit = now
        self._write()

    def _write(self):
        parts = " ".join(f"{k} {v}%" for k, v in self.values.items())
        if self.tty:
            sys.stderr.write(f"\r{parts}")
        else:
            sys.stderr.write(f"progress: {parts}\n")
        sys.stderr.flush()

    def finish(self):
        if self.finished:
            return
        self.finished = True
        if not self.quiet and self.values:
            self._write()
            if self.tty:
                sys.stderr.write("\n")
            sys.stderr.flush()
