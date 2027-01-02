from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

console = Console()

BOX_WIDTH = 49

KEDIS_LOGO = [
    "██╗  ██╗███████╗██████╗ ██╗███████╗",
    "██║ ██╔╝██╔════╝██╔══██╗██║██╔════╝",
    "█████╔╝ █████╗  ██║  ██║██║███████╗",
    "██╔═██╗ ██╔══╝  ██║  ██║██║╚════██║",
    "██║  ██╗███████╗██████╔╝██║███████║",
    "╚═╝  ╚═╝╚══════╝╚═════╝ ╚═╝╚══════╝",
]


class UI:
    @staticmethod
    def print_open_box(title, lines, color="cyan", width=BOX_WIDTH):
        """Prints a box with a titled top edge and a bottom edge but no side
        borders. `lines` are rich-markup strings printed between the edges."""
        inner = width - 2
        label = f" {title} "
        left = (inner - len(label)) // 2
        right = inner - len(label) - left
        console.print(
            f"[{color}]╭{'─' * left}{label}{'─' * right}╮[/{color}]", highlight=False
        )
        for line in lines:
            console.print(line, highlight=False)
        console.print(f"[{color}]╰{'─' * inner}╯[/{color}]", highlight=False)

    @staticmethod
    def print_banner(version="0.5.1", codename="Echo", subtitle="DATABASE CLIENT"):
        # Center the subtitle inside the box (17 spaces for a 15-char subtitle).
        pad = " " * ((BOX_WIDTH - 2 - len(subtitle)) // 2 + 1)
        lines = [""]
        lines += [f"  [bold cyan]{row}[/bold cyan]" for row in KEDIS_LOGO]
        lines += [
            "",
            f"{pad}[bold white]{subtitle}[/bold white]",
            "",
            f"  [yellow]Codename: {codename}[/yellow]",
            f"  [green]Version: {version}[/green]",
            "",
        ]
        UI.print_open_box("KEDIS", lines, color="cyan")

    @staticmethod
    def print_server_ready(host, port, role="master"):
        """The 'server is up' box shown right after the server banner."""
        console.print()
        UI.print_open_box(
            "SERVER ONLINE",
            [
                "",
                "  [bold green]●  Kedis Engine Core Online[/bold green]",
                "",
                f"  [cyan]Listening[/cyan] : [white]{host}:{port}[/white]",
                f"  [cyan]Role[/cyan]      : [white]{role}[/white]",
                "  [cyan]Network[/cyan]   : [white]asyncio event loop[/white]",
                "  [cyan]I/O[/cyan]       : [white]non-blocking[/white]",
                "",
                "  [dim]Press Ctrl+C for a clean shutdown.[/dim]",
                "",
            ],
            color="green",
        )

    @staticmethod
    def print_connection_failed():
        """Connection Failed box followed by the Retry / Standalone / Exit menu."""
        console.print()
        console.print()
        UI.print_open_box(
            "CONNECTION FAILED",
            [
                "",
                "  [bold yellow]⚠  Network database unavailable.[/bold yellow]",
                "",
                "  [white]The remote database could not be reached.[/white]",
                "  [white]Standalone mode can be used instead.[/white]",
                "",
            ],
            color="yellow",
        )
        console.print()
        console.print("  [bold cyan]\\[R][/bold cyan] Retry connection", highlight=False)
        console.print(
            "  [bold green]\\[L][/bold green] Continue in standalone mode",
            highlight=False,
        )
        console.print("  [bold red]\\[Q][/bold red] Exit", highlight=False)
        console.print()

    @staticmethod
    def print_panel(text, title, color):
        console.print(
            Panel(
                text,
                title=f"[bold {color}]{title}[/bold {color}]",
                border_style=color,
                expand=False,
            )
        )

    @staticmethod
    def render_typo(bad_cmd, matches):
        UI.print_panel(
            f"[bold red]❌ Unknown command:[/bold red] '{bad_cmd}'\n"
            f"[bold yellow]💡 Did you mean:[/bold yellow] [green]{matches[0]}[/green]?",
            "Syntax Error",
            "red",
        )

    @staticmethod
    def render_config(response, sub_cmd):
        """Renders dynamic engine tuning results in a beautiful panel."""
        if "error" in response.lower() or "ERR" in response:
            UI.print_panel(
                f"[bold red]❌ {response.lstrip('-')}[/bold red]",
                "Configuration Error",
                "red",
            )
        elif sub_cmd == "SET":
            msg = response.lstrip("+OK ").strip()
            UI.print_panel(
                f"[bold green]✓ Success:[/bold green] [white]{msg}[/white]",
                "⚙️ ENGINE TUNING",
                "green",
            )
        elif sub_cmd == "GET":
            lines = response.split("\n")
            if len(lines) >= 2:
                try:
                    # 🛡️ BULLETPROOF PARSING: Splits by the ") " prefix, strips any residual quotes
                    param = lines[0].split(") ", 1)[-1].strip('"')
                    val = lines[1].split(") ", 1)[-1].strip('"')
                    UI.print_panel(
                        f"Parameter : [bold cyan]{param}[/bold cyan]\n"
                        f"State     : [bold yellow]{val}[/bold yellow]",
                        "🔍 CONFIG SENSOR",
                        "blue",
                    )
                except Exception:
                    console.print(response)
            else:
                console.print(response)

    @staticmethod
    def render_stats(response):
        """Beautifully renders the Engine Stats with the new LRU subsystem divider."""
        lines = response.split("\n")
        if len(lines) > 1:
            formatted_lines = []
            for line in lines:
                if line == "---":
                    formatted_lines.append("[dim]" + "─" * 30 + "[/dim]")
                elif ":" in line:
                    key, val = line.split(":", 1)
                    formatted_lines.append(
                        f"[cyan]{key.ljust(15)}[/cyan]: [yellow]{val}[/yellow]"
                    )

            UI.print_panel("\n".join(formatted_lines), "🔧 DEEP MEMORY MAP", "blue")
        else:
            console.print(f"[bold red]{response}[/bold red]")

    # HOUSEKEEP counters, in display order: (name, label, what it means).
    # `fixes` are the counters that mean something was repaired or freed.
    HOUSEKEEP_ROWS = (
        ("expired", "Expired keys swept", "keys past their TTL that nobody had touched"),
        ("expire_orphans", "Orphan expiry entries", "TTL records whose key was already gone"),
        ("lru_orphans", "Orphan LRU entries", "eviction slots held by keys that no longer exist"),
        ("lru_adopted", "Untracked keys adopted", "keys the LRU had lost sight of, now first to evict"),
        ("reclaimed_bytes", "Memory reclaimed", "wasted container space given back"),
        ("duration_ms", "Duration", "time the pass took"),
        ("keys", "Keys now", "keys in the store after the pass"),
    )
    HOUSEKEEP_FIXES = ("expired", "expire_orphans", "lru_orphans", "lru_adopted", "reclaimed_bytes")

    @staticmethod
    def _human_bytes(n):
        size = float(n)
        for unit in ("B", "KB", "MB", "GB"):
            if size < 1024 or unit == "GB":
                return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
            size /= 1024

    @staticmethod
    def render_housekeep(response):
        """Draws the HOUSEKEEP report (name:value lines) as a table. Anything
        that isn't a report (an error) is printed as plain text."""
        counters = {}
        for line in str(response).split("\n"):
            name, sep, value = line.partition(":")
            if not sep or " " in name:
                console.print(f"[bold red]{escape(str(response))}[/bold red]")
                return
            counters[name.strip()] = value.strip()

        table = Table(
            title="🧹 Housekeeping Pass",
            border_style="cyan",
            title_justify="left",
        )
        table.add_column("Check", style="cyan", no_wrap=True)
        table.add_column("Result", justify="right", no_wrap=True)
        table.add_column("What it means", style="dim")

        def cell(name, value):
            if name == "reclaimed_bytes" and value.isdigit():
                shown = UI._human_bytes(int(value))
            elif name == "duration_ms":
                shown = f"{value} ms"
            else:
                shown = value
            fixed = name in UI.HOUSEKEEP_FIXES and value not in ("0", "")
            return f"[bold green]{escape(shown)}[/bold green]" if fixed else f"[yellow]{escape(shown)}[/yellow]"

        known = {name for name, _, _ in UI.HOUSEKEEP_ROWS}
        for name, label, meaning in UI.HOUSEKEEP_ROWS:
            if name in counters:
                table.add_row(label, cell(name, counters[name]), meaning)
        for name, value in counters.items():  # a counter added later still shows up
            if name not in known:
                table.add_row(escape(name), f"[yellow]{escape(value)}[/yellow]", "")

        console.print(table)
        changed = any(
            counters.get(n, "0") not in ("0", "") for n in UI.HOUSEKEEP_FIXES
        )
        console.print(
            "[green]Cleaned up: see the highlighted rows.[/green]"
            if changed
            else "[dim]Nothing needed cleaning: the store is already tidy.[/dim]"
        )

    @staticmethod
    def render_wrongtype(response, raw_input):
        if "Expected" in response and "Found" in response:
            parts = response.replace("WRONGTYPE Expected ", "").split(", Found ")
            if len(parts) == 2:
                UI.print_panel(
                    "[bold red]❌ Operation against a key holding the wrong kind of value[/bold red]\n\n"
                    f"Expected: [green]{parts[0].strip()}[/green]\n"
                    f"Found:    [yellow]{parts[1].strip()}[/yellow]",
                    "Type Mismatch",
                    "red",
                )
            else:
                console.print(f"[bold red]{response}[/bold red]")
        else:
            target_key = raw_input.split()[1] if len(raw_input.split()) > 1 else "key"
            UI.print_panel(
                f"[bold red]❌ {response.lstrip('-')}[/bold red]\n\n"
                "[white]You attempted to run a command on a key that is built for a different data type.[/white]\n"
                f"[dim]Tip: Use 'TYPE {target_key}' to check the current structure.[/dim]",
                "Type Mismatch",
                "red",
            )

    @staticmethod
    def render_type_sensor(response, raw_input):
        target_name = raw_input.split()[1] if len(raw_input.split()) > 1 else "unknown"
        UI.print_panel(
            f"Key  : [bold white]{target_name}[/bold white]\nType : [bold cyan]{response}[/bold cyan]",
            "🔍 DATATYPE SENSOR",
            "blue",
        )

    @staticmethod
    def render_table(cmd, response, raw_input):
        target_name = raw_input.split()[1] if len(raw_input.split()) > 1 else "*"
        lines = response.split("\n")

        if cmd == "HGETALL" or (cmd.startswith("ZR") and "WITHSCORES" in raw_input.upper()):
            panel_title = (
                "🏎️ Telemetry Dossier" if cmd == "HGETALL" else "⏱️ Live Leaderboard"
            )
            table = Table(
                title=f"{panel_title}: [cyan]{target_name}[/cyan]",
                border_style="cyan",
                title_justify="left",
            )
            table.add_column("Field", style="yellow", justify="right")
            table.add_column("Value", style="green", min_width=25)

            for i in range(0, len(lines), 2):
                try:
                    # 🛡️ BULLETPROOF PARSING: Safe extraction for hashes and leaderboards
                    field = lines[i].split(") ", 1)[-1].strip('"')
                    val = lines[i + 1].split(") ", 1)[-1].strip('"')
                    table.add_row(field, val)
                except IndexError:
                    continue
            console.print(table)
        else:
            title_map = {
                "LRANGE": "List Grid",
                "SMEMBERS": "VIP Paddock",
                "KEYS": "Active Key Radar",
                "ZRANGE": "Leaderboard Grid",
                "ZREVRANGE": "Leaderboard Grid",
                "ZRANGEBYSCORE": "Score Range",
                "HMGET": "Field Values",
                "HKEYS": "Field Names",
                "HVALS": "Hash Values",
                "SINTER": "Intersection",
                "SUNION": "Union",
                "SDIFF": "Difference",
            }
            table = Table(
                title=f"📋 {title_map[cmd]}: [cyan]{target_name}[/cyan]",
                border_style="cyan",
                title_justify="left",
            )
            table.add_column("#", style="dim", justify="right")

            if cmd == "KEYS":
                table.add_column("Key", style="green", min_width=15)
                table.add_column("Type", style="magenta")
                table.add_column("TTL", style="yellow", justify="right")
                table.add_column("Length", style="cyan", justify="right")
            else:
                table.add_column("Value", style="green", min_width=25)

            for line in lines:
                try:
                    # 🛡️ BULLETPROOF PARSING: Safe extraction for active radar and lists
                    idx, remainder = line.split(") ", 1)
                    if cmd == "KEYS":
                        parts = remainder.split(" | ")
                        table.add_row(
                            idx, parts[0].strip('"'), parts[1], parts[2], parts[3]
                        )
                    else:
                        table.add_row(idx, remainder.strip('"'))
                except IndexError:
                    continue
            console.print(table)

    @staticmethod
    def render_stream(key, entries, title="Stream"):
        """Draws stream entries as a table. `entries` is a list of
        (entry_id, [(field, value), ...]). All text is escaped: stream
        values are user data and must never be read as rich markup."""
        noun = "entry" if len(entries) == 1 else "entries"
        plain_title = f"🌊 {title}: {key} ({len(entries)} {noun})"
        table = Table(
            title=f"🌊 {title}: [cyan]{escape(key)}[/cyan] [dim]({len(entries)} {noun})[/dim]",
            border_style="cyan",
            title_justify="left",
            # wide enough that the title never wraps onto a second line
            min_width=min(len(plain_title) + 2, console.width),
        )
        table.add_column("ID", style="cyan", no_wrap=True)
        table.add_column("Field", style="yellow", justify="right")
        table.add_column("Value", style="green", min_width=25, overflow="fold")

        for entry_id, pairs in entries:
            if not pairs:
                table.add_row(escape(entry_id), "", "", end_section=True)
            for n, (field, val) in enumerate(pairs):
                table.add_row(
                    escape(entry_id) if n == 0 else "",
                    escape(field),
                    escape(val),
                    end_section=(n == len(pairs) - 1),
                )
        console.print(table)
