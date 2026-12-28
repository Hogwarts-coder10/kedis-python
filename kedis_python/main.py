import difflib
import os
import sys

# --- BUG FIX: Issue #1 (Linux Kitty Terminal Compatibility) ---

# Intercept and neutralize Kitty's advanced keyboard protocol before
# GNU readline or Rich initializes and breaks the terminal cursor state.

if (
    os.environ.get("TERM") == "xterm-kitty"
    or "kitty" in os.environ.get("TERM", "").lower()
):
    os.environ["KITTY_DISABLE_KEYBOARD_PROTOCOL"] = "1"

    os.environ["TERM"] = "xterm-256color"


from .commands import CommandHandler
from .help_data import render, topics_hint
from .network import NetworkManager
from .parser import (
    BulkString,
    CommandParser,
    ErrorReply,
    IncompleteReply,
    KESPDecoder,
    KESPEncoder,
    LegacyError,
    ProtocolError,
)
from .store import KedisStore
from .textcodec import printable, to_bytes, to_text
from .ui import UI, console

# --- The Command History Hook ---

def _setup_history(readline, register, histfile):
    """Loads the command history and arranges to save it at exit. It never
    raises: a missing file, or one this readline can't parse (libedit rejects an
    empty file with EINVAL, and the first launch leaves exactly that), just means
    starting with a clean history."""
    readline.set_history_length(1000)
    try:
        readline.read_history_file(histfile)
    except OSError:
        pass

    def save():
        try:
            readline.write_history_file(histfile)
        except OSError:
            pass  # read-only home, full disk: not worth a traceback at exit

    register(save)


try:
    import atexit
    import readline

    _setup_history(
        readline,
        atexit.register,
        os.path.join(os.path.expanduser("~"), ".kedis_history"),
    )
except ImportError:
    pass


class KedisClient:
    def __init__(self):
        self.network = NetworkManager()
        self.local_mode = False
        self.suppress_reconnect = False
        self.debug_mode = False
        self.store = None
        self.handler = None
        self.VALID_COMMANDS = []

    def boot(self):
        """The Ignition Sequence"""
        UI.print_banner()

        # 🚀 DYNAMIC AUTOCOMPLETE GENERATOR (TCP MODE)
        try:
            temp_handler = CommandHandler(None)
            engine_commands = list(temp_handler.public_commands)
        except Exception:
            # Fallback if CommandHandler strict-requires a store to initialize
            engine_commands = [
                "SET",
                "GET",
                "DEL",
                "EXPIRE",
                "TTL",
                "FLUSHALL",
                "LPUSH",
                "RPUSH",
                "LPOP",
                "BLPOP",
                "BRPOP",
                "RPOP",
                "LRANGE",
                "LLEN",
                "LINDEX",
                "LSET",
                "LTRIM",
                "LINSERT",
                "LREM",
                "SADD",
                "SMEMBERS",
                "SREM",
                "SISMEMBER",
                "SCARD",
                "SINTER",
                "SUNION",
                "SDIFF",
                "SPOP",
                "HSET",
                "HGET",
                "HGETALL",
                "HDEL",
                "HLEN",
                "HEXISTS",
                "HMGET",
                "HKEYS",
                "HVALS",
                "HINCRBY",
                "ZADD",
                "ZRANGE",
                "ZREM",
                "ZSCORE",
                "ZRANK",
                "ZCARD",
                "ZREVRANGE",
                "ZRANGEBYSCORE",
                "ZINCRBY",
                "KEYS",
                "TYPE",
                "STATS",
                "COMPACT",
                "SLOWLOG",
                "LATENCY",
                "SETBIT",
                "GETBIT",
                "BITCOUNT",
                "BITOP",
                "BITPOS",
                "BITFIELD",
                "PFADD",
                "PFCOUNT",
                "PFMERGE",
                "XADD",
                "XLEN",
                "XRANGE",
                "XREVRANGE",
                "XREAD",
                "XDEL",
                "XTRIM",
            ]

        cli_commands = [
            "MODE",
            "INFO",
            "HELP",
            "DEBUG",
            "DISCONNECT",
            "RECONNECT",
            "CLEAR",
            "CLS",
            "EXIT",
            "QUIT",
            "MULTI",
            "EXEC",
            "DISCARD",
            "WATCH",
            "UNWATCH",
            "REPLICAOF",
            "CONFIG",
        ]
        self.VALID_COMMANDS = engine_commands + cli_commands

        while True:
            try:
                self.network.connect()
                console.print("[green]✓ Network Link Established[/green]")
                console.print(
                    f"[bold blue]Ready (TCP Network Mode) - Connected to {self.network.host}:{self.network.port}[/bold blue]\n"
                )
                break
            except OSError:  # includes ConnectionRefusedError and timeouts
                choice = self._connection_failed_menu()
                if choice == "R":
                    console.print("[dim]Retrying connection...[/dim]")
                    continue
                if choice == "Q":
                    console.print(
                        "\n[bold red]Aborting. Shutting down Kedis CLI...[/bold red]"
                    )
                    sys.exit(0)
                self._init_local_engine()  # "L": standalone mode
                break

        console.print("[dim]Type 'exit', 'quit', or press Ctrl+C to shut down.[/dim]\n")
        self.run_loop()

    def _connection_failed_menu(self) -> str:
        """Shows the Connection Failed screen and returns 'R', 'L' or 'Q'."""
        UI.print_connection_failed()
        while True:
            try:
                choice = console.input("  [bold]>[/bold] ").strip().upper()
            except (EOFError, KeyboardInterrupt):
                return "Q"
            if choice in ("R", "L", "Q"):
                return choice
            console.print("  [dim]Please enter R, L or Q.[/dim]")

    def _init_local_engine(self):
        self.local_mode = True

        # --- THE DRIVETRAIN SELECTOR MENU ---
        engine_text = (
            "[bold cyan]1) appendfsync always[/bold cyan] [dim](Max Safety)[/dim]\n"
            "[white]Forces a physical OS disk write for every single command.\n"
            "Zero data loss on a power cut, but throttles Transactions Per Second (TPS).[/white]\n\n"
            "[bold green]2) appendfsync everysec[/bold green] [dim](Max Speed - Recommended)[/dim]\n"
            "[white]Batches memory writes to the SSD in a background thread once per second.\n"
            "Massive TPS boost, but risks losing 1 second of telemetry if the system crashes.[/white]"
        )
        UI.print_panel(engine_text, "⚙️ SELECT I/O DRIVETRAIN", "blue")

        choice = console.input(
            "[bold yellow]Select mode (1 or 2) [default: 2]: [/bold yellow]"
        ).strip()
        sync_mode = "always" if choice == "1" else "everysec"

        self.store = KedisStore(appendfsync=sync_mode, lru_maxsize=1024)
        self.handler = CommandHandler(self.store)

        # 🚀 DYNAMIC AUTOCOMPLETE GENERATOR (LOCAL MODE)
        engine_commands = list(self.handler.public_commands)
        cli_commands = [
            "MODE",
            "INFO",
            "HELP",
            "DEBUG",
            "DISCONNECT",
            "RECONNECT",
            "CLEAR",
            "CLS",
            "EXIT",
            "QUIT",
            "MULTI",
            "EXEC",
            "DISCARD",
            "REPLICAOF",
            "CONFIG",
            "WATCH",
            "UNWATCH",
        ]
        self.VALID_COMMANDS = engine_commands + cli_commands

        console.print("\n[green]✓ Local Storage Engine Online[/green]")
        console.print(f"[green]✓ I/O Drivetrain Locked: {sync_mode.upper()}[/green]")
        console.print("[green]✓ Command Router Online[/green]")
        console.print("[green]✓ Persistence Layer Online[/green]")
        console.print(
            f"[cyan]Loaded {len(self.store._data)} keys from local persistence.[/cyan]"
        )
        console.print("[bold purple]Ready (Standalone Local Mode).[/bold purple]\n")

    def run_loop(self):
        """The Core Terminal Loop"""
        while True:
            try:
                self._check_radar()

                # Determine prompt debug status
                current_debug = (
                    getattr(self.store, "debug_mode", False)
                    if self.local_mode
                    else self.debug_mode
                )

                # --- BUG FIX: Linux Kitty Terminal & POSIX Readline Invisible Input ---
                if os.name == "posix" and "readline" in sys.modules:
                    if current_debug:
                        prompt = "\001\x1b[1;31m\002echo-debug\001\x1b[0m\002 ❯ "
                    else:
                        prompt = "\001\x1b[1;36m\002echo\001\x1b[0m\002 ❯ "

                    raw_input = input(prompt).strip()

                else:
                    # Windows or fallback (rich handles this fine)
                    prompt = (
                        "[bold red]echo-debug[/bold red] ❯ "
                        if current_debug
                        else "[bold cyan]echo[/bold cyan] ❯ "
                    )
                    raw_input = console.input(prompt).strip()

                if not raw_input:
                    continue

                cmd = raw_input.split()[0].upper()

                # If it's a UI/Client command, handle it and skip the database trip
                if self._handle_client_commands(cmd, raw_input, current_debug):
                    continue

                # Otherwise, execute against the DB and render the result
                self._execute_and_render(cmd, raw_input)

            except KeyboardInterrupt:
                console.print("\n[bold red]Shutting down Kedis...[/bold red]")
                break
            except TypeError as e:
                # Catch-all for engine type errors leaking out
                UI.render_wrongtype(str(e), "key")
            except Exception as e:
                console.print(
                    f"[bold red](error) ERR internal client error: {str(e)}[/bold red]"
                )

        self.network.disconnect()

    def _check_radar(self):
        """Scans for TCP server recovery in the background."""
        if self.local_mode and not self.suppress_reconnect:
            if self.network.ping_radar():
                UI.print_panel(
                    f"[bold yellow]⚠️ Kedis Server detected at {self.network.host}:{self.network.port}[/bold yellow]\n\n"
                    "[white]You are currently using a standalone database.\n\n"
                    "Switching to TCP mode will connect to the server database.\n\n"
                    "Local and server data may differ.[/white]",
                    "Network Available",
                    "yellow",
                )
                choice = (
                    console.input("[bold yellow]Switch? [Y/n]: [/bold yellow]")
                    .strip()
                    .lower()
                )

                if choice == "n":
                    self.suppress_reconnect = True
                    console.print(
                        "[dim]Staying in Standalone Mode. Reconnect radar disabled.[/dim]\n"
                    )
                else:
                    self.network.connect()
                    self.local_mode = False
                    console.print("\n[green]✓ Network Link Re-Established[/green]")
                    console.print(
                        f"[bold blue]Ready (TCP Network Mode) - Connected to {self.network.host}:{self.network.port}[/bold blue]\n"
                    )

    def _handle_client_commands(self, cmd, raw_input, current_debug) -> bool:
        """Processes commands that don't need to hit the database engine."""
        if cmd in ["CLS", "CLEAR"]:
            os.system("cls" if os.name == "nt" else "clear")
            return True

        if cmd in ["EXIT", "QUIT"]:
            console.print("[bold red]Shutting down Kedis...[/bold red]")
            sys.exit(0)

        if cmd == "DEBUG":
            if self.local_mode:
                self.store.debug_mode = not getattr(self.store, "debug_mode", False)
                self.debug_mode = self.store.debug_mode
            else:
                self.debug_mode = not self.debug_mode
                self.network.send_command(raw_input)

            status = (
                "[bold red]ON 🔴[/bold red]"
                if self.debug_mode
                else "[bold green]OFF ⚪[/bold green]"
            )
            console.print(f"\n[dim]🔧 Diagnostic telemetry is now {status}[/dim]\n")
            return True

        if cmd == "DISCONNECT":
            if self.local_mode:
                UI.print_panel(
                    "[white]You are already in Standalone Mode.[/white]",
                    "⚠ NETWORK STATUS",
                    "yellow",
                )
            else:
                console.print("[dim]Closing TCP network connection...[/dim]")
                self.network.disconnect()

                # Manual disconnect means the user wants to STAY local —
                # suppress the radar so it doesn't immediately nag them
                # back to TCP mode the moment it sees the server again.
                self.suppress_reconnect = True

                if self.store is None:
                    self._init_local_engine()
                else:
                    self.local_mode = True

                UI.print_panel(
                    "[bold yellow]✓ Disconnected from Kedis TCP Engine[/bold yellow]\n"
                    "[white]Mode: Standalone (Local Disk)[/white]\n"
                    "[dim]Reconnect radar disabled — use RECONNECT to resume TCP mode.[/dim]",
                    "🔌 CONNECTION CLOSED",
                    "yellow",
                )
            return True

        if cmd == "RECONNECT":
            if not self.local_mode:
                UI.print_panel(
                    "[white]You are already connected to the Kedis TCP Engine.[/white]",
                    "⚠ NETWORK STATUS",
                    "yellow",
                )
            else:
                console.print(
                    "[dim]Attempting manual TCP network re-engagement...[/dim]"
                )

                try:
                    self.network.connect()
                    self.local_mode = False
                    self.suppress_reconnect = False
                    UI.print_panel(
                        "[bold green]✓ Reconnected successfully[/bold green]\n"
                        f"[blue]Mode: TCP Network ({self.network.host}:{self.network.port})[/blue]",
                        "🔌 CONNECTION RESTORED",
                        "green",
                    )
                except OSError:
                    UI.print_panel(
                        "[bold red]✖ Recovery failed. Server is still offline.[/bold red]",
                        "✖ CONNECTION FAILED",
                        "red",
                    )
            return True

        if cmd == "MODE":
            debug_status = (
                "[bold green]ON[/bold green]" if current_debug else "[dim]OFF[/dim]"
            )

            if self.local_mode:
                radar_status = (
                    "[dim]Disabled[/dim]"
                    if self.suppress_reconnect
                    else "[green]Scanning[/green]"
                )
                key_count = len(self.store._data) if self.store else 0

                mode_text = (
                    f"Mode:            [purple]Standalone[/purple]\n"
                    f"Persistence:     [yellow]Local Disk[/yellow]\n"
                    f"Reconnect Radar: {radar_status}\n"
                    f"Debug:           {debug_status}\n"
                    f"Keys Loaded:     [cyan]{key_count}[/cyan]"
                )
                UI.print_panel(mode_text, "Kedis Status", "purple")
            else:
                mode_text = (
                    f"Mode:       [blue]TCP[/blue]\n"
                    f"Host:       [cyan]{self.network.host}[/cyan]\n"
                    f"Port:       [cyan]{self.network.port}[/cyan]\n"
                    f"Connection: [green]Active[/green]\n"
                    f"Debug:      {debug_status}"
                )
                UI.print_panel(mode_text, "Kedis Status", "blue")
            return True

        if cmd == "INFO":
            version = "0.4.1"
            codename = "Echo"

            if self.local_mode:
                key_count = len(getattr(self.store, "_data", {})) if self.store else 0
                exp_count = (
                    len(getattr(self.store, "_expires", {})) if self.store else 0
                )
                aof_file = getattr(self.store, "aof_filename", "kedis.aof")
                aof_size = (
                    f"{os.path.getsize(aof_file) / 1024:.1f} KB"
                    if os.path.exists(aof_file)
                    else "0.0 KB"
                )

                str_c = list_c = set_c = hash_c = zset_c = bit_c = hll_c = stream_c = 0
                if self.store:
                    for val in self.store._data.values():
                        val_type = type(val).__name__

                        if val_type == "list" or val_type == "deque":
                            list_c += 1
                        elif val_type == "set":
                            set_c += 1
                        elif val_type == "dict":
                            hash_c += 1
                        elif val_type == "SkipList":
                            zset_c += 1
                        elif val_type == "HyperLogLog":
                            hll_c += 1
                        elif val_type == "Stream":
                            stream_c += 1
                        else:
                            str_c += 1

                type_breakdown = f"[dim]Str: {str_c} | Lst: {list_c} | Set: {set_c} | Hsh: {hash_c} | ZSet: {zset_c} | Bit: {bit_c} | HLL: {hll_c} | Stream: {stream_c}[/dim]"

                # Dynamically pull the active I/O drivetrain (Safely scoped to Local Mode)
                sync_policy = (
                    self.store.appendfsync.upper()
                    if getattr(self, "store", None)
                    else "UNKNOWN"
                )
                persistence = f"AOF ({sync_policy})"
                current_mode = "Standalone"

            else:
                key_count = exp_count = aof_size = "N/A (Server)"
                type_breakdown = "[dim]N/A (Server)[/dim]"
                persistence = "TCP Stream"
                current_mode = "TCP"

            debug_status = (
                "[bold green]ON[/bold green]" if current_debug else "[dim]OFF[/dim]"
            )

            info_text = (
                f"Version        : [green]{version}[/green]\n"
                f"Codename       : [yellow]{codename}[/yellow]\n\n"
                f"Keys           : [cyan]{key_count}[/cyan]\n"
                f"Breakdown      : {type_breakdown}\n"
                f"Expiring Keys  : [cyan]{exp_count}[/cyan]\n\n"
                f"Persistence    : [yellow]{persistence}[/yellow]\n"
                f"AOF Size       : [magenta]{aof_size}[/magenta]\n\n"
                f"Mode           : [purple]{current_mode}[/purple]\n"
                f"Debug          : {debug_status}"
            )

            UI.print_panel(info_text, "Kedis Information", "blue")

            return True

        if cmd == "HELP":
            tokens = raw_input.split()
            
            if len(tokens) == 1:
                # User just typed "HELP" - show your existing global cheat sheet
                help_text = (
                    "[bold cyan]Core String Commands[/bold cyan]\n"
                    "  [green]SET[/green] key val          : Store a string value\n"
                    "  [green]GET[/green] key              : Retrieve a value\n"
                    "  [green]DEL[/green] key \\[key ...]    : Remove one or more keys\n"
                    "  [green]EXPIRE[/green] key sec       : Set a time-to-live (TTL)\n"
                    "  [green]TTL[/green] key              : Check remaining lifespan\n"
                    "  [green]EXISTS[/green] key \\[key ...] : Count how many keys exist\n"
                    "  [green]TYPE[/green] key             : Type of the value at a key\n"
                    "  [green]FLUSHALL[/green]            : Wipe the entire database\n\n"
                    "[bold cyan]List Commands (Ordered)[/bold cyan]\n"
                    "  [green]LPUSH / RPUSH[/green] k v... : Push to head or tail\n"
                    "  [green]LPOP / RPOP[/green] key     : Pop from head or tail\n"
                    "  [green]BLPOP[/green] key... secs : Pop from head, waiting if empty\n"
                    "  [green]BRPOP[/green] key... secs : Pop from tail, waiting if empty\n"
                    "  [green]LRANGE[/green] k start stop  : Get a list slice\n"
                    "  [green]LLEN[/green] key                   : Length of a list\n"
                    "  [green]LINDEX[/green] key i               : Element at an index\n"
                    "  [green]LSET[/green] key i val             : Replace an element\n"
                    "  [green]LTRIM[/green] k start stop         : Keep only a slice\n"
                    "  [green]LINSERT[/green] key BEFORE|AFTER p v: Insert next to p\n"
                    "  [green]LREM[/green] key count val         : Remove matching elements\n\n"
                    "[bold cyan]Set Commands (Unique)[/bold cyan]\n"
                    "  [green]SADD[/green] key val...      : Add unique members\n"
                    "  [green]SMEMBERS[/green] key         : View all members\n"
                    "  [green]SREM[/green] key val...      : Remove members\n"
                    "  [green]SISMEMBER[/green] key val          : Is it a member?\n"
                    "  [green]SCARD[/green] key                  : Count members\n"
                    "  [green]SINTER[/green] key...              : Members in every set\n"
                    "  [green]SUNION[/green] key...              : Members in any set\n"
                    "  [green]SDIFF[/green] key...               : In the first set only\n"
                    "  [green]SPOP[/green] key [count]           : Remove random members\n\n"
                    "[bold cyan]Hash Commands (Telemetry)[/bold cyan]\n"
                    "  [green]HSET[/green] key field val   : Set a hash field\n"
                    "  [green]HGET[/green] key field       : Get a hash field\n"
                    "  [green]HGETALL[/green] key          : Get the full dossier\n"
                    "  [green]HDEL[/green] key field...           : Delete fields\n"
                    "  [green]HLEN[/green] key                    : Count fields\n"
                    "  [green]HEXISTS[/green] key field              : Is the field there?\n"
                    "  [green]HMGET[/green] key field...           : Get several fields\n"
                    "  [green]HKEYS[/green] key                    : All field names\n"
                    "  [green]HVALS[/green] key                    : All values\n"
                    "  [green]HINCRBY[/green] key field n            : Add to a number field\n\n"
                    "[bold cyan]Sorted Set Commands (Leaderboard)[/bold cyan]\n"
                    "  [green]ZADD[/green] key score val     : Add scored members\n"
                    "  [green]ZRANGE[/green] key start stop  : Get the sorted leaderboard\n"
                    "  [green]ZREM[/green] key member...         : Remove members\n"
                    "  [green]ZSCORE[/green] key member          : A member's score\n"
                    "  [green]ZRANK[/green] key member           : Position, lowest first\n"
                    "  [green]ZCARD[/green] key                  : Count members\n"
                    "  [green]ZREVRANGE[/green] key start stop   : Highest score first\n"
                    "  [green]ZRANGEBYSCORE[/green] key min max  : Members in a score range\n"
                    "  [green]ZINCRBY[/green] key n member       : Add to a score\n\n"
                    "[bold cyan]Bitmap Commands (Bit Arrays)[/bold cyan]\n"
                    "  [green]SETBIT[/green] key offset bit : Set or clear a single bit\n"
                    "  [green]GETBIT[/green] key offset     : Read a single bit value\n"
                    "  [green]BITCOUNT[/green] key \\[s e]    : Count the number of set bits (1s)\n"
                    "  [green]BITOP[/green] op dest src...  : Bitwise AND, OR, XOR, or NOT\n"
                    "  [green]BITPOS[/green] key bit \\[s e] : Find the first bit set to 0 or 1\n"
                    "  [green]BITFIELD[/green] key op...   : Read and write integers inside a string\n\n"
                    "[bold cyan]HyperLogLog Commands (Cardinality)[/bold cyan]\n"
                    "  [green]PFADD[/green] key elem...     : Add elements (1 if the estimate changed)\n"
                    "  [green]PFCOUNT[/green] key...        : Approx. unique count (union if many keys)\n"
                    "  [green]PFMERGE[/green] dest src...   : Merge HyperLogLogs into dest\n\n"
                    "[bold cyan]Stream Commands (Append-only Logs)[/bold cyan]\n"
                    "  [green]XADD[/green] key [MAXLEN n] id|* f v... : Append an entry\n"
                    "  [green]XLEN[/green] key               : Number of entries\n"
                    "  [green]XRANGE[/green] key start end [COUNT n]  : Entries between IDs (- and + = ends)\n"
                    "  [green]XREVRANGE[/green] key end start [COUNT n] : Same, newest first\n"
                    "  [green]XREAD[/green] [COUNT n] [BLOCK ms] STREAMS key... id...  : Read new entries ($ = only new)\n"
                    "  [green]XDEL[/green] key id...         : Delete entries\n"
                    "  [green]XTRIM[/green] key MAXLEN|MINID n : Trim old entries\n\n"
                    "[bold cyan]Consumer Group Commands (Shared Streams)[/bold cyan]\n"
                    "  [green]XGROUP[/green] CREATE key group id|$ : Create a group (also SETID, DESTROY, CREATECONSUMER, DELCONSUMER)\n"
                    "  [green]XREADGROUP[/green] GROUP g c [COUNT n] [BLOCK ms] STREAMS key... id... : Read as a consumer ('>' = new entries)\n"
                    "  [green]XACK[/green] key group id...   : Acknowledge handled entries\n"
                    "  [green]XPENDING[/green] key group     : Entries delivered but not yet acknowledged\n"
                    "  [green]XCLAIM[/green] key group consumer min-idle id... : Take over pending entries\n"
                    "  [green]XAUTOCLAIM[/green] key group consumer min-idle start : Scan and take over idle entries\n"
                    "  [green]XINFO[/green] STREAM|GROUPS|CONSUMERS key \\[group] : Stream, group and consumer details\n\n"
                    "[bold cyan]Transactions (Optimistic Locking)[/bold cyan]\n"
                    "  [green]MULTI / EXEC / DISCARD[/green] : Queue commands, run them together, or throw them away\n"
                    "  [green]WATCH / UNWATCH[/green] key... : Abort EXEC if a watched key changed\n\n"
                    "[bold cyan]Pub/Sub (Broadcast)[/bold cyan]\n"
                    "  [green]SUBSCRIBE[/green] channel      : Listen for messages on a channel\n"
                    "  [green]PUBLISH[/green] channel msg    : Send a message to a channel's subscribers\n\n"
                    "[bold purple]Client Commands (Dashboard)[/bold purple]\n"
                    "  [yellow]KEYS[/yellow]                 : Radar of all active keys\n"
                    "  [yellow]SAVE[/yellow]                 : Write a snapshot to disk\n"
                    "  [yellow]COMPACT[/yellow]              : Compress the AOF log file\n"
                    "  [yellow]HOUSEKEEP[/yellow]            : Sweep expired keys and tidy memory now\n"
                    "  [yellow]REPLICAOF[/yellow]            : Follow another server, or REPLICAOF NO ONE to lead\n"
                    "  [yellow]SLOWLOG[/yellow]              : View slow query telemetry (GET, LEN, RESET)\n"
                    "  [yellow]LATENCY[/yellow]              : View async event loop lag (LAG, DOCTOR)\n"
                    "  [yellow]MODE[/yellow]                 : View current drivetrain (TCP/Local)\n"
                    "  [yellow]INFO[/yellow]                 : View engine telemetry and version\n"
                    "  [yellow]HELP[/yellow]                 : Show this command reference\n"
                    "  [yellow]DEBUG[/yellow]                : Toggle diagnostic logs\n"
                    "  [yellow]DISCONNECT[/yellow]           : Manually drop TCP link, go Standalone\n"
                    "  [yellow]RECONNECT[/yellow]            : Manually reconnect to TCP server\n"
                    "  [yellow]STATS[/yellow]                : Deep Memory Map\n"
                    "  [yellow]CONFIG[/yellow]               : Hot-swap engine dials mid-flight\n"
                    "  [yellow]CLEAR / CLS[/yellow]          : Clear the terminal screen\n"
                    "  [yellow]EXIT / QUIT[/yellow]          : Shut down the client\n"
                )
                UI.print_panel(help_text, "Kedis Command Reference", "yellow")
                console.print(topics_hint())
                return True
                
            else:
                target = tokens[1]
                help_output = render(target)
                
                if help_output:
                    console.print(f"\n{help_output}\n")
                else:
                    console.print(f"[bold red](error) No detailed help available for '{target.upper()}'[/bold red]")
                return True

        return False

    def _execute_and_render(self, cmd, raw_input):
        """The KESP Transmission: Routes execution, decodes KESP, and renders UI."""
        try:
            # 1. TRANSLATE HUMAN TYPING TO KESP BYTES
            kesp_payload = self._encode_kesp_for_engine(raw_input)
            if not kesp_payload:
                console.print(
                    "[bold red](error) Invalid syntax. Check your quotes.[/bold red]"
                )
                return

            if self.local_mode:
                if cmd == "STATS":
                    raw_response = self.handler.execute(["STATS"])
                else:
                    # Feed the KESP bytes to the intake parser
                    tokens, consumed = CommandParser.parse(kesp_payload)
                    if isinstance(tokens, ProtocolError):
                        console.print(f"[red]{tokens.message}[/red]")
                        return
                    if not tokens:
                        return
                    if CommandHandler.requested_block_ms(tokens) is not None:
                        # Nothing else can write in standalone mode, so a
                        # blocked read could never be woken: say why it
                        # answers at once instead of looking broken.
                        console.print(
                            "[dim]standalone mode has no other clients to wake a "
                            "blocked read, so BLOCK returns immediately[/dim]"
                        )
                    raw_response = self.handler.execute(tokens)

                # Route the local Python response through the KESP Exhaust Encoder
                from .parser import KESPEncoder

                kesp_bytes = KESPEncoder.encode(raw_response)

            else:
                # TCP MODE: Send raw KESP bytes across the wire
                try:
                    self.network.sock.sendall(kesp_payload)
                    kesp_bytes = self.network.read_reply()
                except AttributeError:
                    # Fallback if NetworkManager doesn't expose the raw socket
                    kesp_bytes = self.network.send_command(to_text(kesp_payload))

            # 2. TRANSLATE KESP BYTES BACK TO UI TEXT
            value = self._decode_kesp_value(kesp_bytes)
            response_text = self._format_reply(value)

        except OSError:
            self._handle_tcp_crash()
            return
        except Exception as e:
            console.print(
                f"[bold red](error) ERR internal client error: {str(e)}[/bold red]"
            )
            return

        # Stream replies are nested arrays of user data, so they are drawn
        # from the decoded value, ahead of the text-matching branches below.
        if cmd in self.STREAM_VIEWS and self._render_stream_reply(
            cmd, raw_input, value
        ):
            return

        # --- THE GRAND UX INTERCEPTOR (UNIFIED) ---
        if cmd == "COMPACT":
            if "OK" in response_text:
                UI.print_panel(
                    f"[bold green]Compaction Successful[/bold green]\n{response_text}",
                    "🧹 AOF Cleaner",
                    "green",
                )
            else:
                UI.print_panel(
                    f"[bold red]Compaction Failed[/bold red]\n{response_text}",
                    "❌ Error",
                    "red",
                )

        elif cmd == "STATS":
            UI.render_stats(value if isinstance(value, str) else response_text)

        elif cmd == "HOUSEKEEP":
            # response_text wraps a string reply in quotes; the table parses the
            # report itself, so give it the decoded text.
            UI.render_housekeep(value if isinstance(value, str) else response_text)

        elif cmd == "CONFIG":
            tokens = raw_input.split()
            sub_cmd = tokens[1].upper() if len(tokens) > 1 else ""
            UI.render_config(response_text, sub_cmd)

        elif (
            "unknown command" in response_text.lower()
            or "err command not found" in response_text.lower()
        ):
            # 🚀 Use the dynamic dictionary here instead of the hardcoded global
            matches = difflib.get_close_matches(
                cmd, self.VALID_COMMANDS, n=1, cutoff=0.5
            )
            if matches:
                UI.render_typo(cmd, matches)
            else:
                console.print(f"[bold red]{response_text}[/bold red]")

        elif "WRONGTYPE" in response_text:
            UI.render_wrongtype(response_text, raw_input)

        elif cmd == "TYPE":
            if "error" in response_text.lower():
                console.print(response_text)
            else:
                UI.render_type_sensor(response_text, raw_input)

        elif cmd in ["HGETALL", "HMGET", "HKEYS", "HVALS", "LRANGE", "SMEMBERS", "SINTER", "SUNION", "SDIFF", "KEYS", "ZRANGE", "ZREVRANGE", "ZRANGEBYSCORE"]:
            if (
                "error" in response_text.lower()
                or "wrongtype" in response_text.lower()
                or "(empty" in response_text
            ):
                console.print(response_text)
            else:
                UI.render_table(cmd, response_text, raw_input)

        elif cmd == "LATENCY":
            # Strip the literal quotes that the KESP decoder wraps around bulk strings
            clean_text = response_text.strip('"')

            if "DOCTOR" in raw_input.upper() and not clean_text.startswith("(error)"):
                from rich.table import Table

                table = Table(
                    title="🩺 Engine Health Diagnostic",
                    style="cyan",
                    border_style="cyan",
                )
                table.add_column("Metric", justify="left", style="bold white")
                table.add_column("Value", justify="left")

                # Dynamically parse the report from commands.py into table rows
                for line in clean_text.split("\n"):
                    if ":" in line:
                        metric, value = line.split(":", 1)
                        table.add_row(metric.strip(), value.strip())

                console.print(table)
            else:
                console.print(clean_text)

        else:
            console.print(response_text)

    def _encode_kesp_for_engine(self, user_input: str) -> bytes:
        """Packs standard UI typing into strict KESP Array bytes."""
        import shlex

        try:
            tokens = shlex.split(user_input)
        except ValueError:
            return b""

        if not tokens:
            return b""
        return KESPEncoder.encode_command(tokens)

    STREAM_VIEWS = {
        "XRANGE": "Stream Range",
        "XREVRANGE": "Stream Range (newest first)",
        "XREAD": "Stream Read",
        "XREADGROUP": "Group Read",
        "XCLAIM": "Claimed Entries",
        "XAUTOCLAIM": "Auto-claimed Entries",
    }

    def _decode_kesp_value(self, raw_bytes):
        """KESP bytes -> Python value (see parser.KESPDecoder). Nested arrays
        stay nested. Text that lost its final newline is still accepted."""
        if isinstance(raw_bytes, str):
            raw_bytes = to_bytes(raw_bytes)
        try:
            value, _ = KESPDecoder.decode(raw_bytes)
        except IncompleteReply:
            value, _ = KESPDecoder.decode(bytes(raw_bytes) + b"\n")
        return self._printable(value)

    @classmethod
    def _printable(cls, value):
        """Shows raw (non-UTF-8) bytes as \\xNN so no table or message can
        fail to print them. The reply's string types are kept."""
        if isinstance(value, list):
            return [cls._printable(v) for v in value]
        if isinstance(value, str):
            return type(value)(printable(value))
        return value

    def _decode_kesp_for_ui(self, raw_bytes: bytes) -> str:
        """
        Translates raw KESP bytes into the human-readable text strings
        that the UI rendering functions (like render_table) expect.
        """
        if not raw_bytes:
            return "(connection closed)"

        try:
            return self._format_reply(self._decode_kesp_value(raw_bytes))
        except Exception as e:
            return f"(decoder error) {e}"

    @staticmethod
    def _scalar_text(value, quote: bool) -> str:
        if value is None:
            return "(nil)"
        if isinstance(value, LegacyError):
            return str(value)
        if isinstance(value, ErrorReply):
            return f"(error) {value}"
        if isinstance(value, BulkString):
            return f'"{value}"' if quote else str(value)
        if isinstance(value, str):  # simple status
            return str(value)
        return f"(integer) {value}" if quote else str(value)

    @staticmethod
    def _has_nested(items) -> bool:
        return any(isinstance(item, list) for item in items)

    def _format_array(self, items, nested: bool) -> list[str]:
        """Numbered lines for one array. Flat arrays keep the exact
        '1) value' layout the table renderers parse; nested ones use the
        redis-cli style, indenting children under their parent."""
        lines = []
        for n, item in enumerate(items, 1):
            prefix = f"{n}) "
            if isinstance(item, list):
                sub = self._format_array(item, nested) if item else ["(empty array)"]
            else:
                text = self._scalar_text(item, quote=nested)
                if nested and isinstance(item, BulkString):
                    body = (
                        str(item)
                        .replace("\\", "\\\\")
                        .replace('"', '\\"')
                        .replace("\n", "\\n")
                    )
                    text = f'"{body}"'
                sub = [text]
            lines.append(prefix + sub[0])
            lines.extend(" " * len(prefix) + extra for extra in sub[1:])
        return lines

    def _format_reply(self, value) -> str:
        if isinstance(value, list):
            if not value:
                return "(empty array)"
            return "\n".join(self._format_array(value, self._has_nested(value)))
        return self._scalar_text(value, quote=True)

    @staticmethod
    def _stream_entries(raw):
        """[[id, [f, v, ...]], ...] -> [(id, [(f, v), ...]), ...]; None if
        the reply is not shaped like stream entries."""
        out = []
        for entry in raw:
            if not (
                isinstance(entry, list)
                and len(entry) == 2
                and isinstance(entry[0], str)
                and isinstance(entry[1], list)
            ):
                return None
            fields = entry[1]
            if len(fields) % 2 or not all(isinstance(f, str) for f in fields):
                return None
            pairs = [(str(fields[i]), str(fields[i + 1])) for i in range(0, len(fields), 2)]
            out.append((str(entry[0]), pairs))
        return out

    def _render_stream_reply(self, cmd, raw_input, value) -> bool:
        """Draws XRANGE / XREVRANGE / XREAD / XREADGROUP / XCLAIM /
        XAUTOCLAIM replies as stream
        tables. Returns False (nothing printed) when the reply doesn't fit, so
        the generic text path still shows it."""
        if not isinstance(value, list) or not value:
            return False

        title = self.STREAM_VIEWS[cmd]
        groups, footer = [], []
        if cmd == "XAUTOCLAIM":  # [cursor, entries, deleted ids]
            if len(value) != 3 or not all(isinstance(v, list) for v in value[1:]):
                return False
            cursor, value, deleted = value
            if not value:
                return False
            footer.append(f"Next cursor: {cursor}")
            if deleted:
                footer.append(f"Deleted, dropped from pending: {', '.join(deleted)}")
        if cmd == "XREADGROUP":  # name the reader in the title: "Group Read (g/c)"
            words = raw_input.split()
            upper = [w.upper() for w in words]
            if "GROUP" in upper and upper.index("GROUP") + 2 < len(words):
                at = upper.index("GROUP")
                # Typed names are user data: escape them so brackets in a
                # group or consumer name can't be read as markup.
                from rich.markup import escape

                title = f"{title} ({escape(words[at + 1])}/{escape(words[at + 2])})"
        if cmd in ("XREAD", "XREADGROUP"):  # [[key, entries], ...]
            for item in value:
                if not (
                    isinstance(item, list)
                    and len(item) == 2
                    and isinstance(item[0], str)
                    and isinstance(item[1], list)
                ):
                    return False
                entries = self._stream_entries(item[1])
                if entries is None:
                    return False
                groups.append((str(item[0]), entries))
        else:  # XRANGE / XREVRANGE / XCLAIM / XAUTOCLAIM: [entries] for the key typed by the user
            entries = self._stream_entries(value)
            if entries is None:
                return False
            parts = raw_input.split()
            groups.append((parts[1] if len(parts) > 1 else "stream", entries))

        for key, entries in groups:
            UI.render_stream(key, entries, title)
        for line in footer:
            console.print(line, markup=False)
        return True

    def _handle_tcp_crash(self):
        """Gracefully recovers if the TCP server explodes mid-query."""
        crash_text = (
            "[bold yellow]⚠️ FATAL: TCP Link Severed Mid-Session![/bold yellow]\n\n"
            "[white]Do you want to engage emergency hot-swap to the Local Engine?[/white]\n"
            "[dim](Data saved here will not sync to the server)[/dim]"
        )

        UI.print_panel(crash_text, "🚨 Connection Lost", "red")

        choice = (
            console.input(
                "\n[bold yellow]Continue in Standalone Mode? [Y/n]: [/bold yellow]"
            )
            .strip()
            .lower()
        )

        if choice == "n":
            console.print("\n[bold red]Aborting. Shutting down Kedis CLI...[/bold red]")
            sys.exit(0)

        self._init_local_engine()

        UI.print_panel(
            "[green]✓ Local Engine Hot-Swapped Successfully[/green]\n"
            f"[cyan]Loaded {len(self.store._data)} keys from local persistence.[/cyan]",
            "🔧 Emergency Override",
            "green",
        )


def main():
    client = KedisClient()
    client.boot()


if __name__ == "__main__":
    main()
