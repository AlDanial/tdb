"""Core datatypes for multi-language support.

A LanguageProfile bundles three sub-objects, each with exactly ONE consumer:

  - ``adapter``:      AdapterSpec        -> dap/client.py + session/controller.py
  - ``presentation``: Presentation       -> widgets/code_view.py
  - ``capabilities``: ProfileCapabilities -> per-feature gates (statement
                      stepping, task inspection, child processes)

Rules that keep this compartmentalized (see the design spec):
  - one-way dependency: modules read the profile; a profile never imports
    the controller, app, or widgets, and never holds runtime state.
  - capability values are data/callables, not subclass overrides, so
    consumers feature-gate with ``is not None`` / truthiness checks.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from tdb.dap.messages import Event
from tdb.dap.types import Capabilities, StackFrame, Thread


class AdapterNotFoundError(Exception):
    """A debug-adapter executable could not be located.

    ``hint`` is one user-facing line: what to install or which config
    key to set. Raised by AdapterSpec.command(); surfaced by the CLI.
    """

    def __init__(self, hint: str) -> None:
        super().__init__(hint)
        self.hint = hint


class LanguageNotSupportedError(Exception):
    """Language detection or --lang/--adapter resolution failed."""


@dataclass(frozen=True)
class AdapterQuirks:
    """Per-adapter workarounds, read only by session/controller.py."""

    # debugpy ignores `stopOnEntry` for attach requests; the controller
    # pre-arms a `pause` before configurationDone instead. True only
    # for debugpy. (The deferred launch/attach response needs no flag:
    # holding the response until configurationDone is DAP-spec behavior
    # and the controller's fire-and-forget launch future handles it for
    # every adapter.)
    pre_arm_pause_on_attach: bool = False

    # How run-detached delivers Ctrl-C to the debuggee when tdb did not
    # spawn it on pipes itself. "request" -> tdb-owned adapters, via the
    # tdb-private `tdbSignal` request; "pid" -> tdb signals the pid from
    # the DAP `process` event; None -> no way to deliver one.
    interrupt_route: str | None = None

    # Exit codes this adapter reports when the program dies of the SIGINT
    # tdb delivered (gdb DAP: 0; lldb-dap: the signal number, 2). They are
    # indistinguishable from a deliberate exit with that code, so the relay
    # maps them to 130 only after it delivered a Ctrl-C itself.
    sigint_death_codes: tuple[int, ...] = ()

    # True -> tdb spawns the adapter subprocess for attach too and sends
    # the DAP attach request through it (the adapter dials the debuggee).
    # False (debugpy) -> tdb connects straight to the remote DAP server.
    attach_via_adapter: bool = False

    # True (native gdb/lldb attach) -> the attach body needs a local,
    # symbol-bearing copy of the remote executable; the CLI and MCP
    # front ends validate the program path up front. False for adapters
    # that attach without one (debugpy, perl, rdbg).
    attach_requires_local_program: bool = False

    # gdb's DAP attach (`target remote`) leaves the inferior stopped at
    # the stub's entry point and never resumes it; every other adapter's
    # attach yields a running debuggee (lldb-dap resumes on its own).
    # True -> the controller sends a continue after the attach response
    # if the debuggee is still stopped, so attach means "join a running
    # program" uniformly.
    resume_after_remote_attach: bool = False

    # The adapter must first stop at the loader entry so symbols are loaded;
    # the controller then installs initial_source_breakpoints and resumes.
    bootstrap_stop_for_entry_breakpoints: bool = False

    # Local pid attach (gdb `attach PID`) leaves the inferior stopped, and
    # that stop is the user's to keep: the controller waits for it (gdb
    # reports it after the attach response) and resumes only when
    # pause-on-attach was not requested. Distinct from
    # resume_after_remote_attach, whose stub-entry stop is never useful.
    attach_stop_is_pausable: bool = False

    # How the Console view's input line reaches the debuggee's stdin.
    #   "run_in_terminal" (debugpy): the adapter's own launch would hand
    #     the debuggee the adapter's stdin, i.e. tdb's DAP pipe, so tdb
    #     always requests an external terminal and answers runInTerminal
    #     itself with a PipeLauncher (session/terminal.py) on pipes.
    #   "request": a tdb-owned adapter spawns the debuggee on a stdin
    #     pipe and forwards the private `tdbStdin` request into it.
    #   None: no stdin (gdb, lldb-dap, dlv spawn the debuggee themselves).
    stdin_route: str | None = None

    # `--terminal` only: True when the debuggee, running in its own
    # terminal window, is verified to outlive the adapter after a
    # `disconnect` without terminate, so run-detached may really
    # disconnect. Default False (tdb stays attached silently): an
    # adapter opts in only after an empirical check, never by guess.
    # Remote/pid attach sessions ignore this: the debuggee is not the
    # adapter's child there.
    survives_disconnect: bool = False


class AdapterSpec:
    """How to spawn and speak to one debug adapter. Subclass per adapter.

    Instances are stateless: pure data + pure functions.
    """

    id: str = ""
    quirks: AdapterQuirks = AdapterQuirks()
    # How the DAP byte stream is established after spawning `command()`:
    #   "stdio"      — (default) DAP over the subprocess's stdin/stdout.
    #   "spawn_tcp"  — the subprocess serves DAP on a TCP socket and
    #                  announces it on stdout with a line matching
    #                  `listen_regex` (group 1 host, group 2 port);
    #                  the client connects and speaks DAP over TCP.
    #                  Used by adapters with no stdio mode (dlv dap).
    connect_mode: str = "stdio"
    listen_regex: "re.Pattern[str] | None" = None

    def command(self) -> list[str]:
        """Argv for the adapter subprocess (DAP over stdio).

        Raises AdapterNotFoundError with an install hint when the
        executable cannot be found.
        """
        raise NotImplementedError

    def environment(self) -> dict[str, str]:
        """Extra variables for the adapter subprocess, for what must stay
        out of its command line, which any local user can read."""
        return {}

    def event_handlers(self) -> dict[str, Callable[[Event], None]]:
        """DAP events this adapter needs to see itself, for attach."""
        return {}

    def diagnose_exit(self, stderr: str) -> str | None:
        """One user-facing sentence explaining why the adapter process
        exited before tdb was done with it, from its stderr; None when
        the adapter has nothing to add to the raw stderr tail.

        The DAP client appends it to the ConnectionError that fails the
        pending requests, so a known failure signature (gdb's
        "Interpreter `dap' unrecognized") reaches the user with the
        remedy instead of just the debugger's one-liner.
        """
        return None

    def launch_body(
        self,
        *,
        program: str,
        args: list[str],
        cwd: str,
        env: dict[str, str] | None,
        stop_on_entry: bool,
        console: str,
        opts: dict[str, Any],
    ) -> dict[str, Any]:
        """Arguments for the DAP `launch` request.

        ``opts`` carries adapter-specific extras the generic client
        signature doesn't know about (debugpy: just_my_code, python,
        sub_process).
        """
        raise NotImplementedError

    def attach_body(
        self, *, host: str, port: int, opts: dict[str, Any]
    ) -> dict[str, Any]:
        """Arguments for the DAP `attach` request."""
        raise NotImplementedError

    async def after_attach_request(
        self, initialized: asyncio.Event, quitting: asyncio.Event
    ) -> str | None:
        """Runs alongside the session from the moment the attach request
        is sent. An adapter that has to make the debuggee reach it (Python
        pid attach) does that here and returns a name for how it did.
        `initialized` is set when the session starts; the handshake only
        completes after that, so this must not rely on returning first.
        `quitting` is set if the user quits before it does."""
        return None

    def pre_configuration_commands(
        self, path_mappings: list[tuple[str, str]]
    ) -> tuple[str, ...]:
        """Debugger commands required before source breakpoints are sent.

        Attach adapters may need source-path configuration that DAP has
        no portable request for.  The controller runs these commands
        after `initialized` and before `setBreakpoints`.
        """
        return ()

    def detach_prep_commands(self) -> tuple[str, ...]:
        """Debugger console commands run when the user detaches (run
        detached), after every DAP breakpoint has been cleared.

        For adapters whose debugger keeps stop conditions of its own
        (e.g. watchpoints, catchpoints) that DAP cannot clear.  Each is
        sent best-effort via `evaluate` with context "repl".
        """
        return ()

    def pre_stack_trace_commands(self) -> tuple[str, ...]:
        """Debugger commands the DAP client runs once, before its first
        stackTrace request on a connection.

        Some gdb builds (RHEL 8) report no source location for a frame
        -- `info source` says "No current source file" and stackTrace
        frames carry no `source` -- until a `list` has selected the
        default source symtab. Without it tdb never learns where the
        debuggee stopped and the Code View waits forever. Best-effort:
        the client logs a failure and moves on, and never retries.
        """
        return ()

    def breakpoint_query_command(self) -> str | None:
        """REPL command that prints the debugger's own breakpoint list in
        tdb's JSON listing format (see tdb.session.breakpoint_sync).

        Native debuggers with a CLI let the user set breakpoints outside
        DAP (`b 83` at the gdb prompt); the controller evaluates this
        command when the Breakpoints View gains focus to pull those in.
        None -> the adapter has no such side channel; no sync.
        """
        return None

    def initial_source_breakpoints(
        self, *, program: str, cwd: str, stop_on_entry: bool
    ) -> tuple[tuple[str, int], ...]:
        """Source locations that should implement entry-stop.

        Most adapters implement stop-on-entry directly in their launch
        request. Language adapters may return source locations when their native
        debugger's generic entry point is outside user code.
        """
        return ()

    def initial_function_breakpoints(self, *, stop_on_entry: bool) -> tuple[str, ...]:
        """Function names that should implement entry-stop.

        Sibling of initial_source_breakpoints for adapters whose native
        entry stop lands before any source-level frame exists (dlv halts
        at the process entry point with no goroutine yet, so even
        stackTrace fails). The controller installs these as DAP function
        breakpoints before configurationDone and relabels the stop they
        produce "entry".
        """
        return ()

    def hook_function_breakpoints(self) -> tuple[str, ...]:
        """Function names the live breakpoint hooks stop in.

        The native hooks (tdb.h, the Rust `tdb` crate, OCaml `Tdb`) call
        the C symbol `tdb_breakpoint_stop` once a debugger is attached.
        The controller installs these as hidden DAP function breakpoints
        during attach configuration (before configurationDone; gdb keeps
        them pending until it loads the program). Never shown in the
        Breakpoints view. Empty for adapters/modes without a hook.
        """
        return ()

    def pick_exception_filters(self, caps: Capabilities) -> list[str]:
        """Choose exception-breakpoint filters from what the adapter
        advertised in its initialize response. Default: the adapter's
        own defaults."""
        return [
            f["filter"] for f in caps.exception_breakpoint_filters if f.get("default")
        ]


@dataclass(frozen=True)
class ErrorFrame:
    """One stack frame parsed out of a language's fatal-error output."""

    path: str
    line: int
    func: str  # "" when the language doesn't name one


@dataclass(frozen=True)
class ThreadDecoration:
    """Display decision for one DAP thread (see classify_threads)."""

    thread: Thread
    label: str | None  # display override; None -> adapter's name
    hidden: bool  # runtime service thread: hidden unless "show all"


@dataclass(frozen=True)
class InteractiveVariable:
    """A variable the user created from the Evaluate console.

    ``name`` is the label shown under the Variables View's "Interactive"
    scope; ``read_expr`` is the DAP evaluate expression (context
    "watch") that yields its current value. They differ for shells,
    where a bare name is a command, not a value.
    """

    name: str
    read_expr: str


def assignment_matcher(
    pattern: str, *, read: Callable[[str], str] | None = None
) -> Callable[[str], InteractiveVariable | None]:
    """Build an ``interactive_variable`` capability from a regex.

    ``pattern`` must bind the created variable's name in a ``name``
    group; ``read`` turns that name into its read-back expression
    (default: the name itself).
    """
    regex = re.compile(pattern)

    def match(expression: str) -> InteractiveVariable | None:
        m = regex.match(expression)
        if m is None:
            return None
        name = m.group("name")
        return InteractiveVariable(name, read(name) if read else name)

    return match


@dataclass(frozen=True)
class ParsedError:
    """A language's fatal-error text, parsed into modal-ready pieces."""

    header: str  # modal's first line, e.g. "Traceback (most recent call last):"
    message: str  # e.g. "ZeroDivisionError: division by zero"
    frames: list[ErrorFrame]  # OUTERMOST-first (source order), same as Python prints
    # Raw display text for the modal body (below the header line): the
    # language's own error text, verbatim where possible, so source
    # snippets / chained-exception separator sentences / etc. aren't
    # lost. NOT reconstructed from `frames` -- built directly off the
    # original stderr text by the parser. `frames` stays the
    # structured data `_check_stderr_traceback` uses to build synthetic
    # DAP StackFrames.
    detail: str


@dataclass(frozen=True)
class Presentation:
    """Language-specific display knobs, consumed by widgets."""

    # Rich/pygments lexer name for the Code View.
    lexer: str = "text"

    # Parse a language's raw stderr into a ParsedError, or None if no
    # fatal error is present. `exit_code` is the debuggee's real DAP
    # `exited` code when it's available by the time parsing runs (None
    # if it hasn't arrived yet, or the language has no owned child to
    # report one for, e.g. attach mode) -- consulted only by parsers
    # that need it to disambiguate fatal-vs-non-fatal output (perl);
    # parsers with an unambiguous signal of their own (python's
    # traceback header) accept and ignore it. None -> language has no
    # parser (yet).
    parse_error: Callable[[str, int | None], ParsedError | None] | None = None

    # Synthetic-stack-frame display name for an ErrorFrame whose `func`
    # is "" (the language doesn't name a function for that frame, e.g.
    # top-level/compile-time code). Python's fatal-error frames use this
    # historical convention for module-level code; other languages have
    # their own (perl's live stackTrace already falls back to "main" --
    # see adapters/perl/server.py -- so its error-modal synthetic frames
    # match that instead of showing Python's "<module>").
    frame_placeholder: str = "<module>"

    # Rewrite a stack frame's display name (e.g. demangle OCaml's
    # "camlMain__worker_271" -> "Main.worker"). Display-only: DAP frame
    # ids/sources are untouched. None -> show adapter names verbatim.
    frame_name: Callable[[str], str] | None = None

    # True -> double-click / Enter on a variable without children opens
    # its whole value in a modal. For the shells, whose variables are
    # nearly all plain strings the Variables View truncates.
    leaf_value_modal: bool = False


@dataclass(frozen=True)
class ProfileCapabilities:
    """Optional features. None/False means "hidden for this language"."""

    # Map a source path to statement step-units [(start_line, end_line)].
    # None -> no statement-granularity stepping; line mode only.
    compute_step_units: Callable[[str], list[tuple[int, int]]] | None = None

    # "debugpy" -> controller registers ChildProcessManager's
    # debugpyAttach listener. None -> no child-process debugging.
    # (A standard `startDebugging`-based strategy is future work.)
    child_process_strategy: str | None = None

    # True -> the asyncio-task / multiprocessing inspection snippets
    # (tdb.inspection) may be evaluated in the debuggee.
    task_inspection: bool = False

    # True -> the adapter honors a DAP `pause` request while the
    # debuggee is running (required for `tdb --run`). debugpy, the
    # perl adapter, and the bash adapter all do; tcsh gains it with
    # its pause handler; gdb/lldb-dap pending verification.
    pause_while_running: bool = False

    # False -> the adapter ignores DAP breakpoint conditions (it does not
    # advertise supportsConditionalBreakpoints), so `--if` is rejected
    # up front rather than silently stopping on every hit.
    conditional_breakpoints: bool = True

    # True -> breakpoints depend on the build emitting debug info (-g),
    # so an all-unbound file gets a "compiled with debug info?" hint.
    compiled: bool = False

    # "rust" -> Rust-specific concurrency inspection is available.
    # None -> no language-specific concurrency inspection support.
    concurrency_inspection: str | None = None

    # Predicate over a stack frame's name marking frames that have no
    # inspectable locals (e.g. rdbg reports native frames like
    # "[C] Kernel#sleep" when a pause lands inside a C call, with a
    # locals scope holding only %self). After a stop, the initial frame
    # selection skips these so the Variables view opens on a frame that
    # actually has locals; the Stack view still shows the full stack.
    # None -> every frame is selectable (current behavior).
    opaque_frame: Callable[[str], bool] | None = None

    # Live breakpoint hook (`tdb.breakpoint()`, Go's `tdb.Breakpoint()`):
    # True when this top frame is the hook's own helper, so the stop is
    # stepped out of and the user lands in their caller. Takes the
    # StackFrame. None = the language has no such hook.
    breakpoint_hook_frame: Callable[[Any], bool] | None = None

    # Companion to breakpoint_hook_frame for hooks that pause on the line
    # that *calls* the user's code (pytest `--trace` via
    # tdb.pytest_debugger): True when this top frame is such a trampoline,
    # so the stop is stepped *into* and the user lands on the first line
    # of the callee. None = the language has no such hook.
    breakpoint_hook_step_in_frame: Callable[[Any], bool] | None = None

    # Classify the debuggee's threads for display: label domains, hide
    # runtime service threads (OCaml backup threads). Receives all
    # threads plus per-thread stacks (dict may be missing entries —
    # classify without them). Returns decorations in the same order.
    # None -> every thread shown with the adapter's name.
    classify_threads: (
        Callable[[list[Thread], dict[int, list[StackFrame]]], list[ThreadDecoration]]
        | None
    ) = None

    # Map a console expression to the variable it creates (see
    # InteractiveVariable), or None when it creates nothing. The
    # controller tracks matched names and shows them under an
    # "Interactive" scope in the Variables View. None (the field) ->
    # the language's evaluate cannot create variables at all (dlv,
    # ocamlearlybird), so the scope is never shown.
    interactive_variable: Callable[[str], InteractiveVariable | None] | None = None

    # Function tracer for `tdb --trace` / `--trace-discover`: "python" ->
    # the sys.monitoring agent in tdb.trace.agent. None -> the trace modes
    # reject this language (`--trace is not yet supported for X`).
    tracer: str | None = None


@dataclass(frozen=True)
class LanguageProfile:
    """One debuggable language: its default adapter + presentation + gates."""

    id: str
    display_name: str
    adapter: AdapterSpec
    presentation: Presentation = field(default_factory=Presentation)
    capabilities: ProfileCapabilities = field(default_factory=ProfileCapabilities)
