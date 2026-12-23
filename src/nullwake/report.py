"""One self-contained HTML file for a `nullwake scan`: no scripts, no external requests, safe to attach to an email."""
from __future__ import annotations

import datetime as dt
from html import escape as e

from .scan import Report, TableReport, span

LABEL = {"high": "Fix first", "medium": "Look into", "low": "Tidy up"}

CSS = """
:root{--paper:#F7F8FB;--white:#fff;--ink:#141A2E;--muted:#525C72;--rule:#DDE1EA;--indigo:#4F46E5;--bar:#B9C0E8;
--high:#B42318;--medium:#A15C07;--low:#525C72;--ok:#0F7B4B;
--sans:"Schibsted Grotesk",ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;
--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);font:400 16px/1.55 var(--sans)}
main{max-width:62rem;margin:0 auto;padding:2.5rem 1.25rem 4rem}
h1{font-size:clamp(1.8rem,4.5vw,2.7rem);line-height:1.1;letter-spacing:-.02em;margin:0 0 .6rem;text-wrap:balance}
h2{font-size:1.3rem;margin:2.75rem 0 .9rem}
h3{font-size:1.08rem;line-height:1.35;margin:0}
p{margin:0}
.meta{color:var(--muted)}
.find{background:var(--white);border:1px solid var(--rule);border-left-width:5px;border-radius:.4rem;padding:1rem 1.15rem;margin:0 0 .8rem}
.find.high{border-left-color:var(--high)}.find.medium{border-left-color:var(--medium)}.find.low{border-left-color:#9AA3B8}
.find .where{font:500 .88rem/1.4 var(--mono);color:var(--muted);margin:0 0 .25rem;overflow-wrap:anywhere}
.find .sev{font:600 .84rem/1.4 var(--sans);margin-right:.6rem}
.high .sev{color:var(--high)}.medium .sev{color:var(--medium)}.low .sev{color:var(--low)}
.find .why{margin-top:.35rem;color:#2C3550}
details{margin-top:.6rem;font-size:.93rem}
summary{cursor:pointer;color:var(--indigo)}
summary:focus-visible{outline:3px solid #A5B4FC;outline-offset:3px;border-radius:3px}
pre{margin:.5rem 0 0;padding:.75rem .9rem;background:#ECEEF7;border-radius:.35rem;overflow-x:auto;font:400 .85rem/1.5 var(--mono);white-space:pre-wrap;overflow-wrap:anywhere}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:.95rem}
th{text-align:left;font-weight:600;color:var(--muted);border-bottom:2px solid var(--ink);padding:.5rem .9rem .5rem 0;white-space:nowrap}
td{border-bottom:1px solid var(--rule);padding:.6rem .9rem .6rem 0;vertical-align:middle}
td code{font:500 .88rem/1.4 var(--mono);overflow-wrap:anywhere}
.n{text-align:right;white-space:nowrap}
.spark{display:block;width:150px;height:30px}
.spark rect{fill:var(--bar)}.spark .gap{fill:var(--high)}
.st-high{color:var(--high);font-weight:600}.st-medium{color:var(--medium);font-weight:600}.st-ok{color:var(--ok)}.st-none{color:var(--muted)}
.next{margin-top:3rem;padding-top:1.5rem;border-top:2px solid var(--ink)}
.next h2{margin-top:0}.next p+p,.next pre+p,.next p+pre{margin-top:.7rem}
a{color:var(--indigo)}
@media print{details>pre{display:block}body{background:#fff}.find{break-inside:avoid}}
"""


def spark(t: TableReport) -> str:
    if not t.days:
        return ""
    top, n = max(t.days) or 1, len(t.days)
    seen, bars = False, []
    for i, v in enumerate(t.days):
        seen = seen or v > 0
        x, w = i * 150 / n, 150 / n - 1.2
        if v:
            h = max(1.5, 28 * v / top)
            bars.append(f'<rect x="{x:.1f}" y="{30 - h:.1f}" width="{w:.1f}" height="{h:.1f}"/>')
        elif seen:
            bars.append(f'<rect class="gap" x="{x:.1f}" y="28" width="{w:.1f}" height="2"/>')
    return (f'<svg class="spark" viewBox="0 0 150 30" role="img" aria-label="Rows per day for {n} days, '
            f'highest {top:,}">{"".join(bars)}</svg>')


def _status(t: TableReport) -> str:
    if t.error:
        return '<span class="st-none">Could not read</span>'
    worst = min((f.severity for f in t.findings), key=("high", "medium", "low").index, default=None)
    if worst in ("high", "medium"):
        n = sum(f.severity != "low" for f in t.findings)
        return f'<span class="st-{worst}">{n} problem{"s" if n > 1 else ""}</span>'
    if t.column is None:
        return '<span class="st-none">Row count only</span>'
    if any(f.kind == "quiet" for f in t.findings):
        return '<span class="st-none">Not in use</span>'
    return '<span class="st-ok">Healthy</span>'


def headline(r: Report) -> str:
    if not r.scanned:
        return "No table could be read"
    noun = "table" if r.scanned == 1 else "tables"
    if not r.affected:
        return f"{r.scanned} {noun} scanned, no problems found"
    return f"{r.affected} of {r.scanned} {noun} {'has' if r.affected == 1 else 'have'} a problem right now"


def render(r: Report, next_steps: str, css: str | None = None) -> str:
    """`css` replaces the embedded style sheet with other head markup (the website serves it from its own file)."""
    day = f"{dt.datetime.strptime(r.started, '%Y-%m-%d %H:%M UTC'):%d %b %Y, %H:%M} UTC".lstrip("0")
    out = ['<!doctype html><html lang="en"><head><meta charset="utf-8">',
           '<meta name="viewport" content="width=device-width, initial-scale=1">',
           f"<title>{e(headline(r))} · Nullwake scan of {e(r.warehouse)}</title>",
           css if css is not None else f"<style>{CSS}</style>", "</head><body><main>",
           f"<h1>{e(headline(r))}</h1>",
           f'<p class="meta">Nullwake scan of <b>{e(r.warehouse)}</b>, {day}. Each table was compared with its own last '
           f"{r.days} days.</p>"]
    if r.findings:
        out.append("<h2>What needs attention</h2>")
    for f in r.findings:
        out.append(f'<section class="find {f.severity}"><p class="where"><span class="sev">{LABEL[f.severity]}</span>'
                   f"{e(f.table)}</p><h3>{e(f.title)}</h3><p class=\"why\">{e(f.detail)}</p>"
                   f"<details><summary>Check it yourself</summary><pre>{e(f.sql)}</pre></details></section>")
    out.append('<h2>Every table</h2><div class="scroll"><table><thead><tr><th>Table</th><th>Rows per day</th>'
               '<th class="n">Rows scanned</th><th class="n">Newest row</th><th>Result</th></tr></thead><tbody>')
    for t in sorted(r.tables, key=lambda t: t.dataset):
        age = f"{span(t.age_seconds)} ago" if t.age_seconds is not None else ""
        rows = f"{t.rows:,}" if t.rows is not None else ""
        out.append(f"<tr><td><code>{e(t.dataset)}</code></td><td>{spark(t)}</td><td class=\"n\">{rows}</td>"
                   f'<td class="n">{age}</td><td>{_status(t)}</td></tr>')
    out.append("</tbody></table></div>")
    if r.skipped:
        out.append(f'<p class="meta">{r.skipped} more tables were not scanned (raise --max-tables to include them).</p>')
    unread = [t for t in r.tables if t.error]
    if unread:
        out.append(f"<h2>Not read</h2><ul>{''.join(f'<li><code>{e(t.dataset)}</code>: {e(t.error or str())}</li>' for t in unread)}</ul>")
    out.append(f'<section class="next">{next_steps}<p class="meta">{r.queries} read-only queries in {r.seconds:g} seconds, '
               "returning counts and aggregates only. No rows were read into this file and nothing was sent anywhere. It "
               "does name your tables and columns, so share it accordingly.</p></section>")
    out.append("</main></body></html>\n")
    return "".join(out)


def steps(contracts: str | None, connection_file: str | None) -> str:
    text = "<h2>Keep it from happening again</h2><p>A scan is one look. Nullwake runs the same checks on a schedule, tells the " \
           "team that owns the table, and closes the incident when the data recovers.</p>"
    if contracts and connection_file:
        text += (f"<p>Checks for these tables are already drafted, with limits learned from their own history:</p>"
                 f"<pre>nullwake check {e(connection_file)} {e(contracts)}/</pre>")
    return text + ('<p>Want help with what this found? Write to <a href="mailto:hello@nullwake.si">hello@nullwake.si</a> or see '
                   '<a href="https://nullwake.si">nullwake.si</a>.</p>')
