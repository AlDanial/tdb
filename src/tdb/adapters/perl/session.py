"""perl5db session driver.

Owns the debuggee child process (launch mode) or an adopted socket
(attach mode), the stream parser, and the strict one-command-at-a-time
queue. perl5db is a human REPL: a command's response ends at the next
prompt; a prompt with NO command pending means the program stopped.
"""

from __future__ import annotations

import asyncio
import importlib.resources
import logging
import os
import re
import shlex
import shutil
import signal
import tempfile
from typing import Awaitable, Callable

from tdb._winjob import kill_with_parent
from tdb.adapters.perl.protocol import StreamParser
from tdb.adapters.perl import padwalker as _padwalker
from tdb.dap.messages import TOAST_CATEGORY

log = logging.getLogger(__name__)

RunInTerminal = Callable[[list[str], str, dict[str, str]], Awaitable[None]]


# perl -d runs this in place of its plain require. perl5db runs any .perldb in
# the current directory, and tdb may be started in a directory that has nothing
# to do with the program. The directory comes as a path because all chdir then
# needs is search permission, and it works the same on Windows; a directory
# handle covers a path that can't be followed. Both variables go, so that a
# perl the program starts is left as it would be.
PERL5DB_FROM_ROOT = (
    "BEGIN { my ($here) = delete($ENV{TDB_PERL_CWD}) =~ /\\A(.*)\\z/s; "
    "delete $ENV{PERL5DB}; opendir(my $back, '.'); chdir '/'; "
    "require 'perl5db.pl'; chdir $here or eval { $back && chdir $back } "
    'or die "cannot return to $here: $!\\n"; }'
)


class PerlProtocolError(Exception):
    def __init__(self, message: str, tail: str = "") -> None:
        super().__init__(message)
        self.tail = tail


def _perl_single_quote(value: str) -> str:
    """Quote for a Perl single-quoted string literal. Backslash and the
    quote itself are the only escapes; without them an apostrophe in the
    install path breaks the `do` statement, and a Windows UNC path's
    backslashes collapse."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def helpers_path() -> str:
    ref = importlib.resources.files("tdb.adapters.perl") / "helpers.pl"
    return str(ref)


def compile_shim_path() -> str:
    ref = importlib.resources.files("tdb.adapters.perl") / "Devel" / "TdbCompile.pm"
    return str(ref)


# Re-exported for callers/tests that reach PadWalker helpers via this module.
padwalker_dir = _padwalker.padwalker_dir
with_perl5lib = _padwalker.with_perl5lib
ensure_padwalker = _padwalker.ensure_padwalker


class PerlSession:
    def __init__(
        self,
        on_output: Callable[[str, str], None],
        on_stop: Callable[[], None],
    ) -> None:
        self._on_output = on_output
        self._on_stop = on_stop
        self._parser = StreamParser()
        self._process: asyncio.subprocess.Process | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        # Attach-mode control channel (see Devel::TdbRemote::arm_control):
        # a second connection to the debuggee on which any byte written
        # while the program runs interrupts it, standing in for the SIGINT
        # launch mode can send to its owned child.
        self._control_writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task | None = None
        self._pump_tasks: list[asyncio.Task] = []
        # Events collected for the in-flight command; None => no command
        # pending (running or idle-at-prompt).
        self._collect: list[tuple] | None = None
        self._prompt_evt = asyncio.Event()
        self._tail = b""
        self.stopped = False
        self._eof = False
        self.debuggee_pid: int | None = None
        self._exit_status_path: str | None = None

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process else None

    @property
    def eof(self) -> bool:
        """True once the debug socket has genuinely closed (read loop hit
        EOF). Lets callers that force a `command("q")` to try to end the
        session distinguish "it actually closed the connection" from "it
        timed out / replied without dying" -- the two need different
        follow-up handling (see server.py's `_eof_terminated` guard)."""
        return self._eof

    async def wait_exit_code(self, timeout: float = 2.0) -> int:
        """Best-effort real exit code of the owned child (launch mode only).

        Attach mode has no owned child (`self._process` is None) -- always
        0 there. In launch mode, perl5db parks at a live "?" prompt (or the
        debug socket can close on a hard crash) slightly before the OS has
        actually reaped the child, so this waits briefly rather than
        assuming `returncode` is already populated. Bounded so a child that,
        for whatever reason, never exits can't block the event loop
        indefinitely -- falls back to 0 in that case.
        """
        if self._process is None and self._exit_status_path is not None:
            deadline = asyncio.get_running_loop().time() + timeout
            while asyncio.get_running_loop().time() < deadline:
                try:
                    text = open(self._exit_status_path).read().strip()
                except OSError:
                    text = ""
                if text:
                    return int(text)
                await asyncio.sleep(0.05)
            return -1
        if self._process is None:
            return 0
        if self._process.returncode is not None:
            return self._process.returncode
        try:
            await asyncio.wait_for(self._process.wait(), timeout)
        except asyncio.TimeoutError:
            return 0
        return self._process.returncode if self._process.returncode is not None else 0

    async def launch(
        self,
        program: str,
        args: list[str],
        cwd: str,
        env: dict | None,
        perl: str = "perl",
        run_in_terminal: RunInTerminal | None = None,
    ) -> None:
        server_ready = asyncio.get_running_loop().create_future()

        async def _on_connect(reader, writer):
            if not server_ready.done():
                server_ready.set_result((reader, writer))

        server = await asyncio.start_server(_on_connect, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        child_env = dict(env or os.environ)
        # Bundled PadWalker (outer-frame lexicals): probe/build/cache runs
        # perl a few times, so keep it off the event loop. Looked up via
        # the module attribute so tests can monkeypatch `ensure_padwalker`.
        pw = await asyncio.to_thread(ensure_padwalker, perl, child_env)
        if pw.lib_dir:
            child_env = with_perl5lib(child_env, pw.lib_dir)
        if pw.message:
            self._on_output(pw.message + "\n", "console")
        if pw.toast:
            # tdb's own output category: the TUI raises it as a toast
            # (the detail line above already went to the Console View).
            self._on_output(pw.toast + "\n", TOAST_CATEGORY)
        child_env["PERLDB_OPTS"] = f"RemotePort=127.0.0.1:{port}"
        # Devel::TdbCompile (this adapter's own compile-phase shim --
        # see that module's header) arms perl5db to trap during
        # perl's compile phase, so BEGIN blocks become steppable. It
        # only traps statements belonging to `program`, filtered by
        # comparing against exactly the string perl reports in
        # `caller` for it -- which is argv's program path VERBATIM,
        # not resolved/canonicalized (confirmed empirically against
        # perl 5.40.1). This MUST match `program` below exactly, or
        # the filter silently never matches and the whole feature is
        # a no-op.
        #
        # Defensive existence check: as of this writing pyproject.toml's
        # package-data does NOT list Devel/TdbCompile.pm (only
        # helpers.pl and TdbRemote.pm), so a built wheel installed
        # non-editable ships without this file. Passing -MDevel::TdbCompile
        # unconditionally in that case makes perl abort at startup
        # ("Can't locate Devel/TdbCompile.pm in @INC ... BEGIN failed") --
        # launch mode would be entirely broken, not merely missing
        # BEGIN-block stepping. Omit the -I/-M pair and degrade to a
        # normal launch instead. The packaging fix (adding the file to
        # pyproject.toml's package-data) is still required for the
        # feature to actually work out of a wheel -- this only prevents
        # a missing file from taking the whole adapter down.
        adapters_dir = os.path.dirname(helpers_path())
        shim_path = compile_shim_path()
        compile_shim_available = os.path.isfile(shim_path)
        child_env["PERL5DB"] = PERL5DB_FROM_ROOT
        child_env["TDB_PERL_CWD"] = os.path.abspath(cwd)
        argv = [perl, "-d"]
        if compile_shim_available:
            child_env["TDB_COMPILE_FILE"] = program
            argv += [f"-I{adapters_dir}", "-MDevel::TdbCompile"]
        else:
            log.warning(
                "Devel::TdbCompile shim not found at %s -- compile-phase "
                "(BEGIN-block) debugging is unavailable for this launch; "
                "continuing with a normal launch.",
                shim_path,
            )
        argv += [program, *args]
        timeout = 30.0 if run_in_terminal is not None else 15.0
        if run_in_terminal is not None:
            # The debuggee is spawned by the client inside a terminal
            # emulator; we cannot reap it, so a /bin/sh wrapper writes
            # $? (128+n for signal deaths) where wait_exit_code() reads.
            status_dir = tempfile.mkdtemp(prefix="tdb-perl-")
            self._exit_status_path = os.path.join(status_dir, "exit-status")
            wrapped = [
                "/bin/sh",
                "-c",
                f"{shlex.join(argv)}; printf %s $? > "
                f"{shlex.quote(self._exit_status_path)}",
            ]
            await run_in_terminal(wrapped, cwd, child_env)
        else:
            self._process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=cwd,
                env=child_env,
                # stdin is a pipe we own so Console-view input can reach
                # the program's <STDIN> (see write_stdin/close_stdin).
                # perl5db itself talks to us over the RemotePort socket,
                # so fd 0 belongs entirely to the debugged program.
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            kill_with_parent(self._process.pid)
            self._pump_tasks = [
                asyncio.create_task(self._pump(self._process.stdout, "stdout")),
                asyncio.create_task(self._pump(self._process.stderr, "stderr")),
            ]
        try:
            self._reader, self._writer = await asyncio.wait_for(server_ready, timeout)
        except asyncio.TimeoutError:
            if run_in_terminal is not None:
                raise PerlProtocolError(
                    "perl5db never connected — the external terminal did not "
                    "launch perl, or perl is not installed/too old there"
                )
            raise PerlProtocolError(
                "perl5db never connected — is perl installed and >= 5.18?"
            )
        finally:
            server.close()
        self._reader_task = asyncio.create_task(self._read_loop())
        await self._await_prompt(timeout=timeout, terminal=run_in_terminal is not None)
        self.stopped = True
        await self.command(f"do {_perl_single_quote(helpers_path())}")
        if run_in_terminal is not None:
            reply = await self.command("p $$")
            # Fail-closed: pull the pid from the LAST non-empty line of the
            # reply text and require it to be the full line (whitespace
            # aside) -- concatenating every digit from every text event
            # (the old approach) let a single stray digit anywhere in the
            # reply corrupt the pid, and stop() later SIGKILLs whatever
            # that pid names.
            text = "".join(ev[1] for ev in reply if ev[0] == "text")
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            match = re.fullmatch(r"\s*(\d+)\s*", lines[-1]) if lines else None
            if match is not None:
                self.debuggee_pid = int(match.group(1))
            else:
                self.debuggee_pid = None
                log.warning("could not parse debuggee pid from perl5db reply: %r", text)

    async def attach_socket(self, reader, writer) -> None:
        """Adopt an already-connected perl5db socket (attach mode)."""
        self._reader, self._writer = reader, writer
        self._reader_task = asyncio.create_task(self._read_loop())
        await self._await_prompt(timeout=15.0)
        self.stopped = True

    async def _pump(self, stream: asyncio.StreamReader, category: str) -> None:
        while True:
            data = await stream.read(4096)
            if not data:
                return
            self._on_output(data.decode("utf-8", errors="replace"), category)

    async def _read_loop(self) -> None:
        assert self._reader is not None
        while True:
            data = await self._reader.read(4096)
            if not data:
                self._on_stop_eof()
                return
            self._tail = (self._tail + data)[-500:]
            for ev in self._parser.feed(data):
                self._dispatch(ev)

    def _on_stop_eof(self) -> None:
        self.stopped = False
        self._eof = True
        self._prompt_evt.set()  # unblock any waiter; command() checks EOF
        # A real socket close (e.g. after `q`) — as opposed to perl5db's
        # "Debugged program terminated" state, which parks at a live prompt
        # without closing the socket. Route this through on_output so the
        # server can translate it into terminated/exited events.
        self._on_output("", "__eof__")

    def _dispatch(self, ev: tuple) -> None:
        kind = ev[0]
        if kind == "prompt":
            self.stopped = True
            if self._collect is not None:
                self._prompt_evt.set()
            else:
                self._on_stop()  # unsolicited: breakpoint / step landed
        elif self._collect is not None:
            self._collect.append(ev)
        elif kind == "text":
            # perl5db chatter while running (the source-line echo it
            # prints at every stop, termination notices). The socket is
            # a control channel -- program output arrives via the
            # stdout/stderr pipes -- so never surface this as output:
            # forwarding it put the debugged source lines in the
            # Console view.
            log.debug("perl5db chatter: %r", ev[1])

    async def _await_prompt(self, timeout: float, terminal: bool = False) -> None:
        self._collect = []
        try:
            await asyncio.wait_for(self._prompt_evt.wait(), timeout)
        except asyncio.TimeoutError:
            message = (
                "timed out waiting for perl5db prompt in the external "
                "terminal — did the terminal emulator actually run the "
                "launched command?"
                if terminal
                else "timed out waiting for perl5db prompt"
            )
            raise PerlProtocolError(
                message,
                tail=self._tail.decode("utf-8", errors="replace"),
            )
        finally:
            self._prompt_evt.clear()
            self._collect = None
        if self._eof:
            raise PerlProtocolError(
                "perl5db connection closed",
                tail=self._tail.decode("utf-8", errors="replace"),
            )

    async def command(self, text: str, timeout: float = 20.0) -> list[tuple]:
        if self._writer is None:
            raise PerlProtocolError("session not connected")
        self._collect = []
        self._prompt_evt.clear()
        self.stopped = False
        self._writer.write(text.encode("utf-8") + b"\n")
        await self._writer.drain()
        try:
            await asyncio.wait_for(self._prompt_evt.wait(), timeout)
        except asyncio.TimeoutError:
            events, self._collect = self._collect, None
            raise PerlProtocolError(
                f"no prompt after command {text!r}",
                tail=self._tail.decode("utf-8", errors="replace"),
            )
        events, self._collect = self._collect, None
        self._prompt_evt.clear()
        if self._eof:
            raise PerlProtocolError(
                "perl5db connection closed",
                tail=self._tail.decode("utf-8", errors="replace"),
            )
        self.stopped = True
        return events

    async def helper(self, expr: str, timeout: float = 20.0) -> dict:
        events = await self.command(expr, timeout=timeout)
        for ev in events:
            if ev[0] == "json":
                payload = ev[1]
                if "error" in payload:
                    raise PerlProtocolError(f"helper error: {payload['error']}")
                return payload
        raise PerlProtocolError(
            f"helper produced no JSON: {expr!r}",
            tail=self._tail.decode("utf-8", errors="replace"),
        )

    def resume(self, cmd: str) -> None:
        assert self._writer is not None
        self.stopped = False
        self._collect = None
        self._writer.write(cmd.encode("utf-8") + b"\n")

    def _stdin_pipe(self, *, allow_exited: bool = False) -> asyncio.StreamWriter:
        """The owned stdin pipe, or a PerlProtocolError explaining why
        there is none (attach mode, externalTerminal launch, no launch
        yet, or -- unless `allow_exited` -- the program already exited)."""
        if self._process is None or self._process.stdin is None:
            if self._exit_status_path is not None:
                raise PerlProtocolError(
                    "stdin is not available: the program runs in an external "
                    "terminal -- type into that terminal instead"
                )
            if self._writer is not None:
                raise PerlProtocolError(
                    "stdin is not available: the program was attached to, not "
                    "launched by tdb"
                )
            raise PerlProtocolError("stdin is not available: no program launched")
        if self._process.returncode is not None and not allow_exited:
            raise PerlProtocolError("stdin is not available: the program has exited")
        return self._process.stdin

    async def write_stdin(self, text: str) -> None:
        """Forward Console-view input to the program's stdin verbatim (the
        caller decides whether a newline is included)."""
        pipe = self._stdin_pipe()
        if pipe.is_closing():
            raise PerlProtocolError("stdin is not available: already closed (EOF sent)")
        try:
            pipe.write(text.encode("utf-8"))
            await pipe.drain()
        except (BrokenPipeError, ConnectionResetError) as e:
            raise PerlProtocolError(f"stdin write failed: {e}")

    def close_stdin(self) -> None:
        """Send EOF: the program's next <STDIN> returns undef. Closing an
        already-closed pipe is a no-op, matching a second Ctrl-D -- even
        once the program has exited, since the first EOF may be what let
        it finish."""
        pipe = self._stdin_pipe(allow_exited=True)
        if pipe.is_closing():
            return
        if self._process.returncode is not None:
            raise PerlProtocolError("stdin is not available: the program has exited")
        pipe.close()

    def attach_control(self, writer) -> None:
        """Adopt the armed control connection (attach mode)."""
        self._control_writer = writer

    async def wait_for_prompt(self, timeout: float) -> bool:
        """Poll until perl5db sits at a prompt (an unsolicited stop has
        landed). False on timeout or if the socket closed meanwhile."""
        deadline = asyncio.get_running_loop().time() + timeout
        while not self.stopped:
            if self._eof or asyncio.get_running_loop().time() >= deadline:
                return False
            await asyncio.sleep(0.02)
        return not self._eof

    async def release(self) -> None:
        """Attach-mode detach: drop every perl5db breakpoint and resume.

        perl5db keeps its `b` breakpoints after we close the socket; the
        next hit would make it write to a dead peer (SIGPIPE) or read EOF
        at its prompt, which it treats as `q` -- either way the debuggee
        dies. Clearing them and continuing first leaves the program
        running free, exactly as debugpy's disconnect does for Python."""
        # Tell Devel::TdbRemote we are leaving: it closes its end of the
        # control socket first (so our close raises no SIGIO in the
        # debuggee) and marks itself detached (so a breakpoint() reached
        # before our socket close lands does not arm a stop for us). An
        # older Devel::TdbRemote lacks the sub; perl5db just prints an
        # error, which is fine to ignore.
        try:
            await self.helper("Devel::TdbRemote::detach()")
        except PerlProtocolError as e:
            log.warning("detach: Devel::TdbRemote::detach unavailable: %s", e)
        await self.command("B *")
        self.resume("c")
        assert self._writer is not None
        await self._writer.drain()

    def _terminal_debuggee_pid(self) -> int | None:
        """The external-terminal debuggee's pid while it is provably still
        ours, else None. The pid came from perl5db's own `p $$`; the
        debuggee holds the perl5db socket until it exits, so before EOF
        the pid cannot have been reused by an unrelated process."""
        if self._process is not None or self.debuggee_pid is None or self._eof:
            return None
        return self.debuggee_pid

    def interrupt(self) -> bool:
        """Ask the running debuggee to stop: SIGINT the owned child (launch
        mode), write a pause byte on the control channel (attach mode),
        or SIGINT the external-terminal debuggee by its pid. False if
        none is available."""
        if self._process is not None:
            try:
                os.kill(self._process.pid, signal.SIGINT)
                return True
            except (ProcessLookupError, PermissionError):
                return False
        if self._control_writer is not None:
            self._control_writer.write(b"p")
            return True
        pid = self._terminal_debuggee_pid()
        if pid is not None:
            try:
                os.kill(pid, signal.SIGINT)
                return True
            except (ProcessLookupError, PermissionError):
                return False
        return False

    def send_sigint(self) -> None:
        """Deliver SIGINT to the program the way a terminal Ctrl-C would
        (tdbSignal, after tdb detached). Launch mode: the whole process
        group (spawned with start_new_session). --terminal mode: the
        debuggee's pid only (it shares the emulator's group). Raises
        PerlProtocolError when there is nothing to signal.

        perl5db's own $SIG{INT} (DB::catch) turns the signal into a
        debugger stop; the server resolves that stop (see
        PerlDapServer._deliver_pending_sigint)."""
        if os.name == "nt":
            raise PerlProtocolError("SIGINT delivery is not supported on Windows")
        try:
            if self._process is not None:
                if self._process.returncode is not None:
                    raise PerlProtocolError("the program has already exited")
                os.killpg(self._process.pid, signal.SIGINT)
            elif self.debuggee_pid is not None and self.debuggee_pid > 1:
                if self._terminal_debuggee_pid() is None:
                    raise PerlProtocolError("the program has already exited")
                os.kill(self.debuggee_pid, signal.SIGINT)
            else:
                raise PerlProtocolError("no debuggee to signal")
        except (ProcessLookupError, PermissionError) as e:
            raise PerlProtocolError(f"cannot signal the program: {e}") from e

    async def stop(self) -> None:
        # Before the reader is cancelled: whether the debuggee had
        # already gone (EOF) decides if its pid may still be signalled.
        terminal_pid = self._terminal_debuggee_pid()
        tasks = [t for t in [self._reader_task, *self._pump_tasks] if t is not None]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._writer is not None:
            self._writer.close()
        if self._control_writer is not None:
            self._control_writer.close()
            self._control_writer = None
        if self._process is not None:
            # Close our end of the stdin pipe before reaping: a write
            # transport left open past loop shutdown surfaces as an
            # "Event loop is closed" unraisable warning at teardown.
            if self._process.stdin is not None and not self._process.stdin.is_closing():
                self._process.stdin.close()
            # The whole group (spawned with start_new_session): a process
            # the program started can hold our pipes, and wait() would
            # block on them forever. No grace: perl5db is no longer
            # listening, so SIGTERM buys nothing.
            from tdb._proc import stop_group

            await stop_group(self._process, grace=0, kill_grace=2.0)
        if terminal_pid is not None:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.kill(terminal_pid, sig)
                except (ProcessLookupError, PermissionError):
                    break
                await asyncio.sleep(0.05)
        if self._exit_status_path is not None:
            shutil.rmtree(os.path.dirname(self._exit_status_path), ignore_errors=True)
            self._exit_status_path = None
