# The live dashboard

`granule tui PATH` renders a live, self-refreshing view of one GranuleDB store in a
terminal. It is a monitoring tool, not an editor: the store is opened **read-only**,
so the dashboard can sit beside a writer process safely, and Ctrl-C never damages the
file.

```
python -m granuledb.tui PATH [--expr EXPR] [--refresh SECONDS]
granule tui PATH [--expr EXPR] [--refresh SECONDS]
```

`--expr` is any expression the query engine accepts (`cpu{host="web1"}`, `rate(req[5m])`,
`avg_over_time( ... )`); label values in a selector are quoted, exactly as
`Store.append` writes them. Without it the dashboard plots the series with the most
points, and an aggregate with no group-by is captioned by the expression itself rather
than by its empty label set. `--refresh` is the auto-refresh interval in seconds
(default `1.0`).

## Public API

`run()` is the entry point; the three pure helpers are importable and testable without a
terminal. All four signatures are fixed by `docs/CONTRACT.md`:

```python
def run(path: str | os.PathLike[str], *, expr: str | None = None,
        refresh_s: float = 1.0) -> int
def window_for_preset(key: str) -> int          # "1".."5" -> ns
def scale_window(current_ns: int, direction: int) -> int   # +1 grow, -1 shrink
def layout(rows: int, cols: int) -> dict        # header/chart/spark/table/status
```

`window_for_preset` maps `"1"`..`"5"` to 5m, 15m, 1h, 6h and 24h; any other key raises
`GranuleError`. `scale_window` multiplies by 1.5 when `direction > 0` and by exactly
2/3 when `direction < 0` (integer arithmetic, so repeated zooming is repeatable), then
clamps to `[30s, 30d]`; `direction == 0` only clamps. `layout` returns the row count of
each region; the five values sum to `rows` in the full layout, and below `60x16` it
returns `{"header": 0, "chart": 0, "spark": 0, "table": 0, "status": 1}` so the caller
draws the compact line instead.

## Layout

Five regions, top to bottom. Here is a real 80x24 frame drawn from a three-series
store (trailing blanks trimmed for display; the dashboard always writes every row to
the full width):

```
 GranuleDB  demo.granule                 3 series · 1.3k pts · 9.5 KiB · 0 pt/s
 cpu{host="web1"}                                            60 pts · last 1.83
        6│⠀⠀⠀⠀⠀⠀⠀⢀⣀⠤⠒⠊⡇⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⡠⠔⠒⢹⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀
  5.33333│⠀⠀⠀⠀⣀⠤⠊⠁⠀⠀⠀⠀⡇⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣀⠔⠉⠁⠀⠀⠀⢸⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀
  4.66667│⡠⠤⠒⠉⠀⠀⠀⠀⠀⠀⠀⠀⢣⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣀⡠⠔⠊⠉⠀⠀⠀⠀⠀⠀⠀⠘⡄⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀
        4│⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢸⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⡠⠔⠒⠉⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⡇⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀
  3.33333│⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢸⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣀⠤⠒⠉⠁⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⡇⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀
  2.66667│⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢸⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣀⡠⠔⠊⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⡇⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀
        2│⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢸⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⡠⠤⠒⠉⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⡇⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣀
  1.33333│⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠘⡄⠀⠀⠀⠀⠀⠀⠀⣀⠤⠒⠉⠁⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢣⠀⠀⠀⠀⠀⠀⠀⠀⡠⠔⠒⠉⠀
 0.666667│⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⡇⠀⠀⠀⣀⡠⠔⠊⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢸⠀⠀⠀⠀⣀⠤⠒⠉⠀⠀⠀⠀⠀
        0│⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⡧⠤⠒⠉⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢸⠤⠔⠊⠉⠀⠀⠀⠀⠀⠀⠀⠀⠀
 ▆▆▆▆▇▇▇▇▇▇████▃▁▁▁▁▂▂▂▂▂▂▃▃▃▃▃▃▃▄▄▄▄▄▄▅▅▅▅▅▅▅▆▆▆▆▆▆▆▇▇▇▇▇▇████▄▁▁▁▁▂▂▂▂▂▂▂▃▃▃▃
series              points  last  age
─────────────────────────────────────
▸ cpu{host="web1"}     900  1.83  now
  mem{host="web1"}     300   0.5  now
  disk                  60  3.67  now





 q quit · r refresh · +/− window · 1..5 preset · TAB next series
```

At 120x40 the chart simply grows (20 plot rows) and the table shows more series; the
layout is computed from the terminal size, never hard-coded. The chart and the
sparkline both end at the last usable column.

- **Header** — the `GranuleDB` wordmark in the accent colour, the store path, and a
  right-aligned status strip: series count, total points, file size and the current
  ingest rate. On narrow terminals the path shrinks to its basename and then the
  status strip is trimmed from the left, so the freshest numbers survive.
- **Chart** — a braille line plot (`term.charts.braille_plot`) of the selected
  expression over the rolling window, drawn to fill whatever rows are available. Its
  caption names the expression and the newest sample.
- **Sparkline** — one line built from the same downsampled samples, so the overall
  shape stays visible even when the plot is only a few rows tall. The samples are
  resampled to the full strip width, so a sparse series still draws edge to edge.
- **Table** — a scrolling series table (`term.table.render_table`): name, points,
  last value and age. The selected row is highlighted; a footer reports how many
  series are scrolled out of view.
- **Status line** — the key hints on the left, the active window and refresh interval
  on the right.

## Keys

| Key | Action |
| --- | --- |
| `q`, `Esc` | Quit |
| `r` | Refresh immediately |
| `+`, `=` | Zoom out: window × 1.5 |
| `-`, `_` | Zoom in: window × 0.67 |
| `1` … `5` | Window preset: 5m, 15m, 1h, 6h, 24h |
| `TAB` | Plot the next series (and pin it) |
| `↑`, `↓`, `k`, `j` | Move the selection |
| `PgUp`, `PgDn` | Move the selection one page |
| `Home`, `g` / `End`, `G` | First / last series |
| `Enter`, `Space` | Pin the selected series as the plotted expression |
| `a` | Unpin: go back to `--expr` or the most populated series |

Windows are clamped to `[30s, 30d]`. After `TAB` or `Enter` the dashboard follows the
selected series until `a` clears the pin, so the plot does not jump back on the next
tick.

## Refresh and liveness

There is never a `sleep()` in the loop. `stdscr.timeout(int(refresh_s * 1000))` bounds
`getch()`, and a timeout return re-reads the store; a key press is handled immediately.
Every tick calls `Store.refresh()` and re-reads `series()`/`stats()`, which is what
makes appends from another process appear live. The ingest rate is an exponential
average over those ticks, so it settles instead of flickering.

Reading is bounded for the UI thread: a plain series name with few enough samples is
read directly and plotted exactly; a dense series or a full expression goes through
`query.Query` on a fixed grid, and the largest resulting series is plotted. Samples are
then averaged down to a few thousand points, which is all the braille grid can show.

## Small terminals

Below **60 columns** or **16 rows** the dashboard collapses to one line instead of
failing. The line keeps the wordmark and as much of the status strip as fits, then the
`q quit` hint, and finally shrinks to the bare wordmark on absurdly narrow screens:

```
GranuleDB  demo.granule · 3 series · 1.3k pts · 9.7 KiB · 0 pt/s · q quit   (80 cols)
GranuleDB · 3 series · 1.3k pts · 9.7 KiB · 0 pt/s                           (50 cols)
GranuleDB · s                                                               (13 cols)
GranuleDB                                                                   (12 cols)
```

If the store cannot be read (for example the writer is mid-compaction) the error is
shown in the chart caption or on the second line, and the dashboard keeps retrying on
the next tick rather than exiting.

## When `curses` is unavailable

The dashboard needs `curses`, imported lazily inside `run()` so that
`import granuledb.tui` works everywhere. Some Python builds omit it — notably the
official Windows installers, which need the port instead:

```
pip install windows-curses
```

When the module is missing, or when stdout is not a tty (a pipe, a file, CI), `run()`
raises `GranuleError`. The `granule tui` subcommand does its own `isatty` check before
calling `run()` and exits **2** with:

```
granule: tui needs a terminal; try 'granule query PATH EXPR --format chart' instead
```

Neither case leaves the terminal in a broken state: the screen mode is only entered
after both checks pass.

Static alternatives that need no curses and no tty:

```
granule chart PATH EXPR        # render a plot once and exit
granule tail PATH EXPR         # follow new samples as plain lines
granule query PATH EXPR        # evaluate an expression once
```

If the dashboard is interrupted (Ctrl-C, `q`, or an exception in the drawing code),
`noecho`, `cbreak` and the alternate screen are always undone in a `finally` block, so
the shell prompt comes back normal.
