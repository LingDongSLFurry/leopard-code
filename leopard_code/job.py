"""Run a blocking model turn off the terminal loop, with real SIGINT cancellation."""
from __future__ import annotations

import asyncio
import multiprocessing
import os
import signal
from contextlib import contextmanager
from multiprocessing.connection import Connection

from . import shell
from .agent import Agent, Redirect
from .config import Profile
from .types import Turn


class Reporter:
    def __init__(self, pipe: Connection):
        self.pipe = pipe
        self.pending = False
        self.interruptible = False

    def request(self, signum, frame):
        # Only a replaceable model request can be interrupted by guidance.
        # Never interrupt a shell command, history mutation or pipe write.
        self.pending = True
        if self.interruptible:
            self.interruptible = False
            raise Redirect

    @contextmanager
    def listening(self):
        try:
            self.interruptible = True
            if self.pending:
                raise Redirect
            yield
        finally:
            self.interruptible = False

    def take(self):
        self.pending = False
        self.pipe.send(("pull", None))
        return self.pipe.recv()

    def stream(self, action, data):
        self.interruptible = False
        self.pipe.send((action, data))
        self.interruptible = True
        if self.pending:
            raise Redirect

    def wait(self, name):
        self.pipe.send(("wait", name))

    def preview(self, line):
        self.stream("preview", line)

    def compression(self, status):
        self.pipe.send(("compression", status))

    def delta(self, text):
        self.stream("delta", text)

    def end_reply(self):
        self.pipe.send(("end", None))

    def command(self, cmd, cwd, workspace):
        self.pipe.send(("command", (cmd, cwd if cwd != workspace else None)))

    def command_done(self, result):
        self.pipe.send(("result", result))

    def final(self, text):
        pass  # Already streamed by the API adapter.


def run_turn(pipe: Connection, agent: Agent, name: str, profile: Profile, text: str | Turn, local: bool):
    # This worker owns the blocking request; the terminal stays responsive
    # even during DNS, long tool calls or a slow stream.
    history = agent.history
    start = len(history)
    outcome = None
    dialogue = []
    try:
        signal.signal(signal.SIGINT, signal.default_int_handler)
        reporter = Reporter(pipe)
        signal.signal(signal.SIGUSR1, reporter.request)
        pipe.send(("ready", None))
        if local:
            result = shell.run(text, agent.cwd, agent.shell_timeout)
            pipe.send(("local", result))
        else:
            agent.submit(text, name, profile, reporter, steering=reporter, dialogue=dialogue)
    except KeyboardInterrupt:
        outcome = "cancelled"
    except Exception as exc:
        outcome = str(exc) or type(exc).__name__
    try:
        # A compaction replaces the prefix as well as appending new turns.
        # Sending just an append delta would resurrect the old history.
        changed = agent.history is not history
        patch = (agent.history if changed else agent.history[start:], changed, agent.compressions,
                 agent.windows, dialogue)
        pipe.send(("done", (outcome, patch)))
    except (BrokenPipeError, OSError, KeyboardInterrupt):
        pass
    finally:
        pipe.close()


class Job:
    def __init__(self, notify, agent, name, profile, text, local):
        ctx = multiprocessing.get_context("spawn")
        self.reader, writer = ctx.Pipe()
        self.worker = ctx.Process(target=run_turn, args=(writer, agent, name, profile, text, local), daemon=True)
        self.notify = notify
        self.local = local
        self.pending: list[Turn] = []
        self.loop = asyncio.get_running_loop()
        self.ready = self.cancelled = False
        try:
            self.worker.start()
        except BaseException:
            self.reader.close()
            raise
        finally:
            writer.close()
        self.loop.add_reader(self.reader.fileno(), self.receive)

    def interrupt(self, sig=signal.SIGINT):
        if self.ready and self.worker.is_alive():
            try:
                os.kill(self.worker.pid, sig)
            except ProcessLookupError:
                pass

    def steer(self, text: Turn):
        # Wake once per batch. The worker pulls the text when ready, so
        # even a long paste during a shell command cannot fill the pipe.
        self.pending.append(text)
        if not self.local and len(self.pending) == 1:
            self.interrupt(signal.SIGUSR1)

    def cancel(self):
        if not self.cancelled:
            self.cancelled = True
            self.pending.clear()
            self.interrupt()

    def receive(self):
        # Bound work per tick even if a local model emits many tiny deltas.
        for _ in range(64):
            try:
                action, value = self.reader.recv()
            except (EOFError, OSError):
                action, value = "done", ("模型进程意外退出。", None)
            if action == "ready":
                self.ready = True
                if self.cancelled:
                    self.interrupt()
                elif self.pending and not self.local:
                    self.interrupt(signal.SIGUSR1)
            elif action == "pull":
                try:
                    self.reader.send(self.pending)
                except (BrokenPipeError, OSError):
                    pass
                else:
                    self.pending.clear()
                    if not self.cancelled:
                        self.notify("steered", None)
            elif action == "done":
                self.close()
                if self.cancelled:
                    value = ("cancelled", value[1])
                self.notify(action, value)
                return
            elif not self.cancelled:
                self.notify(action, value)
            if not self.reader.poll():
                break

    def close(self):
        if not self.loop.is_closed():
            self.loop.remove_reader(self.reader.fileno())
        self.reader.close()
        self.worker.join(timeout=0.65)
        if self.worker.is_alive():
            self.worker.terminate()
            self.worker.join(timeout=0.25)
        self.worker.close()
