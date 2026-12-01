# -*- coding: utf-8 -*-
"""
Self-hosted queue config panel.

Runs an aiohttp server INSIDE the bot process, so `cfg.update()` is a direct
await: validation, the live in-memory objects, the database write and the
on_change triggers all happen exactly as they do for a slash command. An
outside process writing MySQL would skip all four.

Bind is localhost only -- put nginx in front and use basic auth. There is no
auth in here on purpose; do not expose the port directly.

Hooks (three lines, same shape as spl_autoreport):
    bot/__init__.py   from . import webpanel
    bot/events.py     await bot.webpanel.start()        # in on_ready
    nginx             proxy_pass http://127.0.0.1:8200;
"""

import json
import traceback

from aiohttp import web

from core.client import dc
from core.console import log
from core.cfg_factory import Variables, VariableTable
import bot

HOST = "127.0.0.1"
PORT = 8200

# Public path nginx mounts this on. Every in-page link is relative and resolves
# against the <base> tag, so the panel works under a sub-path without the app
# knowing its own URL. Set to "/" if you ever move it to its own subdomain.
BASE = "/panel/"

_runner = None


# ---------------------------------------------------------------- lookup

def _channel_label(qc):
    """'guild > #channel' when discord can still resolve it, else the raw id."""
    chan = dc.get_channel(qc.id)
    if chan is None:
        return str(qc.id), ""
    guild = getattr(getattr(chan, "guild", None), "name", "")
    return f"#{chan.name}", guild


def _iter_queues():
    """(queue_channel, queue) for every queue the bot currently has loaded."""
    for qc in bot.queue_channels.values():
        for q in qc.queues:
            yield qc, q


def _find_queue(channel_id: int, name: str):
    for qc, q in _iter_queues():
        if qc.id == channel_id and q.name.lower() == name.lower():
            return qc, q
    return None, None


# ---------------------------------------------------------------- rendering

def _esc(v):
    return (
        str(v).replace("&", "&amp;").replace("<", "&lt;")
        .replace(">", "&gt;").replace('"', "&quot;")
    )


def _field(var, value, prefix=""):
    """One input for one config variable, chosen by variable type.

    `value` is the current value as a string (or list, for tables) exactly as
    cfg.readable() produced it, which is the same shape validate() expects
    back -- so the round-trip needs no conversion on either side.
    """
    name = _esc(prefix + var.name)
    cur = "" if value is None else value

    if isinstance(var, VariableTable):
        cols = list(var.variables.keys())
        rows = cur if isinstance(cur, list) else []
        lines = "\n".join(
            "\t".join(str(r.get(c) or "") for c in cols) for r in rows
        )  # escaped once below, on output
        hint = "One row per line"
        css_class = ""
        if len(cols) > 1:
            hint += f", columns tab-separated: {', '.join(cols)}"
            hint += ". Tab inserts a tab inside the box; Shift+Tab leaves it."
            css_class = ' class="table-input"'
        return (
            f'<textarea name="{name}" rows="8" spellcheck="false"{css_class}>{_esc(lines)}</textarea>'
            f'<p class="hint">{hint}</p>'
        )

    if isinstance(var, Variables.BoolVar):
        # Tri-state. "unset" is a real, distinct value here -- a plain checkbox
        # would collapse unset into off and silently clobber inherited defaults.
        opts = [("on", "On"), ("off", "Off")]
        if not var.notnull:
            opts.append(("none", "Unset"))
        out = ['<div class="seg">']
        for v, lbl in opts:
            checked = str(cur) == v or (cur in (None, "") and v == "none")
            out.append(
                f'<label><input type="radio" name="{name}" value="{v}"'
                f'{" checked" if checked else ""}><span>{lbl}</span></label>'
            )
        out.append("</div>")
        return "".join(out)

    if isinstance(var, Variables.OptionVar):
        opts = "".join(
            f'<option value="{_esc(o)}"{" selected" if str(cur) == o else ""}>{_esc(o)}</option>'
            for o in var.options
        )
        blank = "" if var.notnull else '<option value="">(unset)</option>'
        return f'<select name="{name}">{blank}{opts}</select>'

    if isinstance(var, Variables.TextVar):
        return f'<textarea name="{name}" rows="3">{_esc(cur)}</textarea>'

    if isinstance(var, Variables.IntVar):
        return f'<input type="number" name="{name}" value="{_esc(cur)}">'

    if isinstance(var, Variables.DurationVar):
        return (
            f'<input type="text" name="{name}" value="{_esc(cur)}" placeholder="00:03:00">'
            '<p class="hint">hh:mm:ss</p>'
        )

    return f'<input type="text" name="{name}" value="{_esc(cur)}">'


# Discord's hard limit is 2000 characters per message; leave room for the
# command prefix and a code fence.
MSG_LIMIT = 1850


def _chunk_cfg(prefix, data):
    """Split a config dict into as few !set_*_cfg commands as will fit Discord.

    Greedy: keep adding keys until the rendered command would exceed the limit,
    then start a new one. A single oversized key (start_direct_msg, maps) ends
    up alone in its own command, which is what the hand-written setup doc did.
    """
    def render(d):
        return prefix + " " + json.dumps(d, ensure_ascii=False)

    out, cur = [], {}
    for k, v in data.items():
        trial = dict(cur)
        trial[k] = v
        if cur and len(render(trial)) > MSG_LIMIT:
            out.append(render(cur))
            cur = {k: v}
        else:
            cur = trial
    if cur:
        out.append(render(cur))
    return out


def _export_blocks(qc, q):
    """Everything needed to recreate this queue somewhere else, in paste order."""
    qcfg = q.cfg.readable()
    ccfg = qc.cfg.readable()

    roles = []
    for src in (ccfg, qcfg):
        for key in ("admin_role", "moderator_role", "captains_role",
                    "promotion_role", "blacklist_role", "whitelist_role"):
            v = src.get(key)
            if v and v != "@everyone" and v not in roles:
                roles.append(v)

    blocks = []
    if roles:
        blocks.append(("Roles to create first",
                       "\n".join("- " + r for r in roles)))
    blocks.append((
        "Enable the channel and create the queue",
        f"/channel enable\n/queue create_pickup name:{q.name} size:{qcfg.get('size', '')}"
    ))
    for i, cmd in enumerate(_chunk_cfg("!set_channel_cfg", ccfg), 1):
        blocks.append((f"Channel config ({i})", cmd))
    for i, cmd in enumerate(_chunk_cfg(f"!set_queue_cfg {q.name}", qcfg), 1):
        blocks.append((f"Queue config ({i})", cmd))
    blocks.append((
        "Verify",
        f"/channel show\n/queue show queue:{q.name}"
    ))
    return blocks


def _export_markdown(qc, q):
    chan, guild = _channel_label(qc)
    head = f"# {q.name} — setup commands\n\nExported from {guild} {chan}\n"
    body = "\n".join(
        f"\n## {title}\n\n```\n{text}\n```\n" for title, text in _export_blocks(qc, q)
    )
    return head + body


PAGE = """<!doctype html>
<html><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<base href="{base}">
<title>{title} &middot; SPL</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Big+Shoulders+Display:wght@600;800&family=IBM+Plex+Mono:wght@400;600&family=Barlow+Condensed:wght@400;500;600&display=swap" rel="stylesheet">
<script>
  // Runs in <head> before any paint -- setting it later flashes the default.
  try {{
    document.documentElement.setAttribute(
      "data-theme", localStorage.getItem("spl-theme") || "dust");
  }} catch (e) {{ document.documentElement.setAttribute("data-theme", "dust"); }}
</script>
<style>
  /* Palettes copied verbatim from splstats.net's style.css so the two never
     drift apart. Selection persists in localStorage under the same key, so
     picking a scheme on the site carries over to the panel. */
[data-theme="dust"] {{
  --bg: #16140e;
  --panel: #201c13;
  --panel-edge: #2e2818;
  --text: #e6dfc8;
  --muted: #8d8465;
  --accent: #d07127;
  --accent-soft: rgba(208, 113, 39, 0.12);
  --accent-soft2: rgba(208, 113, 39, 0.03);
  --win: #7ea15a;
  --loss: #b0533b;
}}

[data-theme="nightops"] {{
  --bg: #0d1117;
  --panel: #141b24;
  --panel-edge: #1c2430;
  --text: #dbe3ec;
  --muted: #6b7a8f;
  --accent: #4ea3a0;
  --accent-soft: rgba(78, 163, 160, 0.16);
  --accent-soft2: rgba(78, 163, 160, 0.03);
  --win: #6fbf87;
  --loss: #d1604f;
}}

[data-theme="coldsteel"] {{
  --bg: #0b1015;
  --panel: #111820;
  --panel-edge: #1a232e;
  --text: #dde5ed;
  --muted: #63748a;
  --accent: #4f9ed9;
  --accent-soft: rgba(79, 158, 217, 0.17);
  --accent-soft2: rgba(79, 158, 217, 0.03);
  --win: #6fbf87;
  --loss: #d1604f;
}}

[data-theme="ember"] {{
  --bg: #101112;
  --panel: #191a1c;
  --panel-edge: #262829;
  --text: #e9eaec;
  --muted: #7a7d80;
  --accent: #cf5f3a;
  --accent-soft: rgba(207, 95, 58, 0.16);
  --accent-soft2: rgba(207, 95, 58, 0.03);
  --win: #7fc7a4;
  --loss: #cf5f3a;
}}

[data-theme="deepteal"] {{
  --bg: #0a1013;
  --panel: #0f1c1f;
  --panel-edge: #16262a;
  --text: #d9e8e7;
  --muted: #5d7a7d;
  --accent: #3fbfa8;
  --accent-soft: rgba(63, 191, 168, 0.18);
  --accent-soft2: rgba(63, 191, 168, 0.03);
  --win: #7fc78f;
  --loss: #d9705a;
}}

[data-theme="gunmetal"] {{
  --bg: #0e0f11;
  --panel: #16181c;
  --panel-edge: #23252a;
  --text: #eceef1;
  --muted: #71747a;
  --accent: #7fc7a4;
  --accent-soft: rgba(232, 233, 236, 0.10);
  --accent-soft2: rgba(232, 233, 236, 0.02);
  --win: #7fc7a4;
  --loss: #d1705f;
}}

[data-theme="odgreen"] {{
  --bg: #12140f;
  --panel: #1a1d14;
  --panel-edge: #262a1d;
  --text: #e4e6d9;
  --muted: #7d8470;
  --accent: #8fae4b;
  --accent-soft: rgba(143, 174, 75, 0.16);
  --accent-soft2: rgba(143, 174, 75, 0.03);
  --win: #cfd8a8;
  --loss: #c2603f;
}}

[data-theme="ash"] {{
  --bg: #0f0f10;
  --panel: #191919;
  --panel-edge: #272728;
  --text: #e6e6e7;
  --muted: #79797d;
  --accent: #b9bec4;
  --accent-soft: rgba(185, 190, 196, 0.13);
  --accent-soft2: rgba(185, 190, 196, 0.02);
  --win: #83bf94;
  --loss: #c9695a;
}}

[data-theme="crimson"] {{
  --bg: #120e0e;
  --panel: #1c1616;
  --panel-edge: #2a2020;
  --text: #ece1e1;
  --muted: #8a7676;
  --accent: #c0392b;
  --accent-soft: rgba(192, 57, 43, 0.17);
  --accent-soft2: rgba(192, 57, 43, 0.03);
  --win: #7fb08a;
  --loss: #c0392b;
}}

[data-theme="glacier"] {{
  --bg: #0c1114;
  --panel: #131b20;
  --panel-edge: #1e272e;
  --text: #dfe9ee;
  --muted: #6a7d88;
  --accent: #7ec8e3;
  --accent-soft: rgba(126, 200, 227, 0.16);
  --accent-soft2: rgba(126, 200, 227, 0.03);
  --win: #7fc7a4;
  --loss: #d1705f;
}}

[data-theme="nightshade"] {{
  --bg: #100e14;
  --panel: #191622;
  --panel-edge: #262032;
  --text: #e7e2ef;
  --muted: #7d7691;
  --accent: #9b7ede;
  --accent-soft: rgba(155, 126, 222, 0.17);
  --accent-soft2: rgba(155, 126, 222, 0.03);
  --win: #7fc7a4;
  --loss: #d1705f;
}}

/* the one light scheme -- every color is inverted, not just swapped around,
   so borders stay visible and the accent still reads on a pale panel */
[data-theme="bone"] {{
  --bg: #e9e3d5;
  --panel: #f3eee3;
  --panel-edge: #d2c9b5;
  --text: #2a2620;
  --muted: #766e5f;
  --accent: #a8541f;
  --accent-soft: rgba(168, 84, 31, 0.15);
  --accent-soft2: rgba(168, 84, 31, 0.03);
  --win: #4c7a37;
  --loss: #a33d2a;
}}

  :root {{
    --edge: var(--panel-edge);
    --ok: var(--win); --err: var(--loss);
    --disp:"Big Shoulders Display",sans-serif;
    --cond:"Barlow Condensed",sans-serif;
    --mono:"IBM Plex Mono",ui-monospace,monospace;
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--text);
          font:16px/1.5 var(--cond); }}
  a {{ color:var(--accent); }}

  header {{ border-bottom:1px solid var(--edge); background:var(--panel); }}
  header .in {{ max-width:860px; margin:0 auto; padding:14px 20px;
                display:flex; align-items:baseline; gap:14px; }}
  header .mark {{ font-family:var(--disp); font-size:22px; font-weight:800;
                  letter-spacing:1px; text-transform:uppercase; }}
  header .crumb {{ font-family:var(--mono); font-size:12px; color:var(--muted);
                   letter-spacing:1.5px; text-transform:uppercase; }}
  header .right {{ margin-left:auto; display:flex; align-items:center; gap:14px;
                   font-family:var(--mono); font-size:12px; }}
  #theme-pick {{ width:auto; padding:4px 8px; font:11.5px var(--mono);
    letter-spacing:1px; text-transform:uppercase; background:var(--bg);
    color:var(--muted); border:1px solid var(--edge); cursor:pointer; }}
  #theme-pick:hover {{ color:var(--text); }}

  .wrap {{ max-width:860px; margin:0 auto; padding:26px 20px 70px; }}
  h1 {{ font-family:var(--disp); font-size:40px; font-weight:800; margin:0;
        letter-spacing:0.5px; text-transform:uppercase; line-height:1; }}
  .sub {{ font-family:var(--mono); font-size:12.5px; color:var(--muted);
          margin:8px 0 24px; letter-spacing:1px; }}

  /* section tabs */
  .tabs {{ display:flex; flex-wrap:wrap; gap:8px; margin-bottom:18px; }}
  .tabs button {{ font-family:var(--mono); font-size:13px; letter-spacing:1.5px;
    text-transform:uppercase; color:var(--muted); background:none;
    border:1px solid var(--edge); padding:6px 15px; cursor:pointer; }}
  .tabs button:hover {{ color:var(--text); border-color:var(--muted); }}
  .tabs button.on {{ color:var(--bg); background:var(--accent); border-color:var(--accent); }}

  section {{ display:none; }}
  section.on {{ display:block; }}

  .var {{ padding:14px 16px; border:1px solid var(--edge); border-bottom:0;
          background:var(--panel); }}
  section .var:last-of-type {{ border-bottom:1px solid var(--edge); }}
  .var.changed {{ box-shadow:inset 3px 0 0 var(--accent); }}
  .var .title {{ display:block; font-family:var(--cond); font-size:17px;
                 font-weight:600; letter-spacing:0.3px; }}
  .desc {{ color:var(--muted); font-size:13.5px; white-space:pre-line;
           margin:2px 0 10px; }}
  .hint {{ color:var(--muted); font-family:var(--mono); font-size:11px;
           margin:5px 0 0; }}

  input[type=text], input[type=number], select, textarea {{
    width:100%; padding:8px 10px; background:var(--bg); color:var(--text);
    border:1px solid var(--edge); font:14px var(--mono); }}
  input:focus, select:focus, textarea:focus {{
    outline:none; border-color:var(--accent); }}
  textarea {{ resize:vertical; line-height:1.6; }}

  /* tri-state segmented control */
  .seg {{ display:inline-flex; border:1px solid var(--edge); }}
  .seg label {{ position:relative; }}
  .seg input {{ position:absolute; opacity:0; pointer-events:none; }}
  .seg span {{ display:block; padding:6px 16px; cursor:pointer;
    font-family:var(--mono); font-size:12.5px; letter-spacing:1.5px;
    text-transform:uppercase; color:var(--muted);
    border-right:1px solid var(--edge); }}
  .seg label:last-child span {{ border-right:0; }}
  .seg span:hover {{ color:var(--text); }}
  .seg input:checked + span {{ background:var(--accent); color:var(--bg); }}

  .bar {{ position:sticky; bottom:0; margin-top:22px; padding:14px 0;
          background:linear-gradient(to top, var(--bg) 70%, transparent);
          display:flex; align-items:center; gap:16px; }}
  button.save {{ font-family:var(--mono); font-size:13px; font-weight:600;
    letter-spacing:2px; text-transform:uppercase; padding:12px 30px;
    background:var(--accent); color:var(--bg); border:0; cursor:pointer; }}
  button.save:hover {{ filter:brightness(1.1); }}
  .count {{ font-family:var(--mono); font-size:12px; color:var(--muted); }}

  .msg {{ padding:11px 15px; margin-bottom:20px; border:1px solid var(--edge);
          font-family:var(--mono); font-size:13px; white-space:pre-wrap; }}
  .msg.ok {{ border-color:var(--ok); }}
  .msg.err {{ border-color:var(--err); }}

  .qgroup {{ margin-bottom:22px; }}
  .qgroup h2 {{ font-family:var(--mono); font-size:12px; letter-spacing:2px;
    text-transform:uppercase; color:var(--muted); margin:0 0 8px; }}
  .qrow {{ display:flex; align-items:baseline; gap:12px; padding:13px 16px;
    border:1px solid var(--edge); border-bottom:0; background:var(--panel);
    text-decoration:none; color:var(--text); }}
  .qgroup .qrow:last-child {{ border-bottom:1px solid var(--edge); }}
  .qrow:hover {{ background:var(--edge); }}
  .qrow .n {{ font-family:var(--cond); font-size:19px; font-weight:600; }}
  .qrow .m {{ font-family:var(--mono); font-size:11.5px; color:var(--muted);
              margin-left:auto; }}

  .lede {{ color:var(--muted); font-size:14.5px; margin:0 0 22px; max-width:60ch; }}
  .exp {{ margin-bottom:16px; border:1px solid var(--edge); background:var(--panel); }}
  .exp-h {{ display:flex; align-items:center; justify-content:space-between;
    padding:9px 14px; border-bottom:1px solid var(--edge);
    font-family:var(--mono); font-size:12px; letter-spacing:1.5px;
    text-transform:uppercase; color:var(--muted); }}
  .exp pre {{ margin:0; padding:13px 14px; overflow-x:auto;
    font:12.5px/1.6 var(--mono); color:var(--text); white-space:pre-wrap;
    word-break:break-all; max-height:340px; }}
  .copy {{ font-family:var(--mono); font-size:11px; letter-spacing:1.5px;
    text-transform:uppercase; color:var(--muted); background:none;
    border:1px solid var(--edge); padding:4px 12px; cursor:pointer; }}
  .copy:hover {{ color:var(--text); border-color:var(--muted); }}
  .copy.done {{ color:var(--bg); background:var(--ok); border-color:var(--ok); }}
</style>
</head><body>
<header><div class="in">
  <span class="mark">SPL</span>
  <span class="crumb">Queue Config</span>
  <span class="right">
    <a href="https://splstats.net/">stats &rarr;</a>
    <select id="theme-pick" aria-label="Color scheme">
      <option value="dust">Dust</option>
      <option value="nightops">Night Ops</option>
      <option value="coldsteel">Cold Steel</option>
      <option value="ember">Ember</option>
      <option value="deepteal">Deep Teal</option>
      <option value="gunmetal">Gunmetal</option>
      <option value="odgreen">OD Green</option>
      <option value="ash">Ash</option>
      <option value="crimson">Crimson</option>
      <option value="glacier">Glacier</option>
      <option value="nightshade">Nightshade</option>
      <option value="bone">Bone</option>
    </select>
  </span>
</div></header>
<div class="wrap">{body}</div>
<script>
// Tabs. Sections are rendered inline and toggled here rather than fetched, so
// switching never loses edits made on another tab -- the whole form posts at once.
(function () {{
  var tabs = document.querySelectorAll('.tabs button');
  var secs = document.querySelectorAll('section');
  tabs.forEach(function (t) {{
    t.addEventListener('click', function () {{
      tabs.forEach(function (x) {{ x.classList.remove('on'); }});
      secs.forEach(function (s) {{ s.classList.remove('on'); }});
      t.classList.add('on');
      document.getElementById('sec-' + t.dataset.sec).classList.add('on');
    }});
  }});

  // Flag edited rows and count them, so it's obvious what a save will touch.
  var count = document.querySelector('.count');
  function refresh() {{
    var n = document.querySelectorAll('.var.changed').length;
    if (count) count.textContent = n ? n + ' change(s) pending' : 'no changes';
  }}
  document.querySelectorAll('.var').forEach(function (row) {{
    ['input', 'change'].forEach(function (ev) {{
      row.addEventListener(ev, function () {{
        row.classList.add('changed'); refresh();
      }});
    }});
  }});
  refresh();

  // Multi-column table textareas (e.g. Maps' name/pool columns) are edited as
  // tab-separated lines, but a plain textarea's Tab key just moves focus to the
  // next field instead of typing a tab character. Capture it here and insert a
  // real tab at the cursor instead, so the tab-separated format is actually
  // typeable by hand. Shift+Tab is left alone as the way to tab out of the box.
  document.querySelectorAll('textarea.table-input').forEach(function (ta) {{
    ta.addEventListener('keydown', function (e) {{
      if (e.key !== 'Tab' || e.shiftKey) return;
      e.preventDefault();
      var start = ta.selectionStart, end = ta.selectionEnd;
      ta.value = ta.value.slice(0, start) + '\t' + ta.value.slice(end);
      ta.selectionStart = ta.selectionEnd = start + 1;
      ta.dispatchEvent(new Event('input', {{ bubbles: true }}));
    }});
  }});

  // Theme picker. Same localStorage key as the stats site.
  var sel = document.getElementById('theme-pick');
  if (sel) {{
    sel.value = document.documentElement.getAttribute('data-theme') || 'dust';
    sel.addEventListener('change', function () {{
      document.documentElement.setAttribute('data-theme', sel.value);
      try {{ localStorage.setItem('spl-theme', sel.value); }} catch (e) {{}}
    }});
  }}

  // Copy buttons on the export page.
  document.querySelectorAll('.copy').forEach(function (btn) {{
    btn.addEventListener('click', function () {{
      var pre = document.getElementById('b' + btn.dataset.i);
      navigator.clipboard.writeText(pre.textContent).then(function () {{
        btn.textContent = 'Copied';
        btn.classList.add('done');
        setTimeout(function () {{
          btn.textContent = 'Copy'; btn.classList.remove('done');
        }}, 1400);
      }});
    }});
  }});
}})();
</script>
</body></html>
"""


async def index(request):
    groups = {}
    for qc in bot.queue_channels.values():
        chan, guild = _channel_label(qc)
        groups[(guild, chan, qc.id)] = (qc, list(qc.queues))

    n_queues = sum(len(v[1]) for v in groups.values())
    body = ['<h1>Queues</h1>', f'<p class="sub">{n_queues} queue{"" if n_queues == 1 else "s"} loaded</p>']
    if not groups:
        body.append("<p>No channels enabled.</p>")
    for (guild, chan, _id), (qc, queues) in sorted(groups.items()):
        head = f"{_esc(guild)} &rsaquo; {_esc(chan)}" if guild else _esc(chan)
        body.append(f'<div class="qgroup"><h2>{head}</h2>')
        if not queues:
            body.append(
                f'<a class="qrow" href="channel/{qc.id}">'
                f'<span class="n">channel settings</span>'
                f'<span class="m">no queues yet</span></a>'
            )
        for q in queues:
            body.append(
                f'<a class="qrow" href="queue/{qc.id}/{_esc(q.name)}">'
                f'<span class="n">{_esc(q.name)}</span>'
                f'<span class="m">{qc.id}</span></a>'
            )
        body.append("</div>")

    return web.Response(
        text=PAGE.format(title="Queues", body="".join(body), base=BASE),
        content_type="text/html")


# ---------------------------------------------------------------- shared form/save
# Queues and channels use the same config system (CfgFactory + Config). A queue
# page shows the queue's own tabs plus its channel's tabs in ONE form, so one
# save covers both. Channel fields are posted with a "ch__" prefix because the
# two factories are separate namespaces.

CH = "ch__"


def _blocks_for(qc, q):
    """(cfg, factory, field prefix, tab label override, note) per config block on a page."""
    chan, _ = _channel_label(qc)
    blocks = []
    if q is not None:
        blocks.append((q.cfg, q.cfg_factory, "", {}, ""))
    blocks.append((
        qc.cfg, qc.cfg_factory, CH, {"General": "Channel"},
        f"Channel-wide: these apply to every queue in {_esc(chan)}."
    ))
    return blocks


def _cfg_form(blocks, title, sub, msg=""):
    tabs, secs = [], []
    for cfg, factory, prefix, rename, note in blocks:
        values = cfg.readable()
        sections = [x for x in (factory.sections or ["General"])
                    if any((v.section or "General") == x for v in factory.variables.values())]
        for section in sections:
            i = len(tabs)
            tabs.append(
                f'<button type="button" data-sec="{i}"'
                f'{" class=on" if i == 0 else ""}>{_esc(rename.get(section, section))}</button>'
            )
            body = [f'<section id="sec-{i}"{" class=on" if i == 0 else ""}>']
            if note:
                body.append(f'<p class="lede">{note}</p>')
            for var in factory.variables.values():
                if (var.section or "General") != section:
                    continue
                desc = f'<p class="desc">{_esc(var.description)}</p>' if var.description else ""
                body.append(
                    f'<div class="var"><label class="title">{_esc(var.display)}</label>'
                    f"{desc}{_field(var, values.get(var.name), prefix)}</div>"
                )
            body.append("</section>")
            secs.append("".join(body))

    out = [f"<h1>{_esc(title)}</h1>", f'<p class="sub">{sub}</p>', msg,
           '<div class="tabs">', *tabs, "</div><form method=post>", *secs,
           '<div class="bar"><button class="save" type="submit">Save</button>'
           '<span class="count"></span></div></form>']
    return web.Response(
        text=PAGE.format(title=title, body="".join(out), base=BASE),
        content_type="text/html")


def _collect(posted, cfg, factory, prefix):
    """Changed fields only, as {var: raw string or rows}."""
    current = cfg.readable()
    data = {}
    for var in factory.variables.values():
        key = prefix + var.name
        if key not in posted:
            continue
        # Browsers submit textarea line breaks as \r\n; the bot stores \n.
        # Without this every multi-line field looks changed on every save.
        raw = posted[key].replace("\r\n", "\n")

        if isinstance(var, VariableTable):
            cols = list(var.variables.keys())
            rows = []
            for line in raw.splitlines():
                if not line.strip():
                    continue
                cells = line.split("\t")
                cells += [""] * (len(cols) - len(cells))
                rows.append({c: cells[i].strip() for i, c in enumerate(cols)})
            # readable() gives None for empty cells, the form posts "" -- compare as strings
            cur_rows = [{c: "" if r.get(c) is None else str(r.get(c)) for c in cols}
                        for r in (current.get(var.name) or [])]
            if rows != cur_rows:
                data[var.name] = rows
            continue

        # Only send what actually changed. Untouched settings never enter the
        # payload, so a save can't clobber something the form rendered oddly.
        cur = current.get(var.name)
        cur_s = "" if cur is None else str(cur).replace("\r\n", "\n")
        if raw == cur_s or (raw == "none" and cur is None):
            continue
        data[var.name] = raw
    return data


async def _cfg_save(request, blocks, label):
    """Apply a posted form to every block on the page. Returns status html."""
    who = request.headers.get("X-Panel-User", "?")
    posted = await request.post()
    saved, errors = [], []

    for cfg, factory, prefix, _rename, _note in blocks:
        data = _collect(posted, cfg, factory, prefix)
        if not data:
            continue
        where = "channel" if prefix else label
        try:
            await cfg.update(dict(data))
        except Exception as e:
            log.error(f"[webpanel] {who}: update failed on {where}: {e}")
            errors.append(f"{where}: {e}")
            continue
        log.info(f"[webpanel] {who}: {where}: updated {', '.join(data.keys())}")
        saved += [f"{'channel ' if prefix else ''}{k}" for k in data.keys()]

    if errors:
        done = f" (saved: {_esc(', '.join(saved))})" if saved else ""
        return f'<div class="msg err">{_esc("; ".join(errors))}{done}</div>'
    if not saved:
        return '<div class="msg">Nothing changed.</div>'
    return f'<div class="msg ok">Saved &mdash; {_esc(", ".join(saved))}</div>'


# ---------------------------------------------------------------- queue pages

def _queue_sub(qc, q):
    chan, guild = _channel_label(qc)
    return (
        f'{(_esc(guild) + " &rsaquo; ") if guild else ""}{_esc(chan)}'
        f' &middot; <a href="./">all queues</a>'
        f' &middot; <a href="export/{qc.id}/{_esc(q.name)}">export</a>'
    )


async def queue_form(request, msg=""):
    channel_id = int(request.match_info["channel_id"])
    qc, q = _find_queue(channel_id, request.match_info["name"])
    if q is None:
        raise web.HTTPNotFound(text="Queue not found")
    return _cfg_form(_blocks_for(qc, q), q.name, _queue_sub(qc, q), msg)


async def queue_save(request):
    channel_id = int(request.match_info["channel_id"])
    qc, q = _find_queue(channel_id, request.match_info["name"])
    if q is None:
        raise web.HTTPNotFound(text="Queue not found")
    msg = await _cfg_save(request, _blocks_for(qc, q), q.name)
    return _cfg_form(_blocks_for(qc, q), q.name, _queue_sub(qc, q), msg)


# ---------------------------------------------------------------- channel-only page
# Only linked for channels with no queues yet; otherwise the settings live on
# every queue page.

def _find_channel(channel_id: int):
    return bot.queue_channels.get(channel_id)


async def channel_form(request, msg=""):
    qc = _find_channel(int(request.match_info["channel_id"]))
    if qc is None:
        raise web.HTTPNotFound(text="Channel not found")
    chan, guild = _channel_label(qc)
    sub = f'{(_esc(guild) + " &rsaquo; ") if guild else ""}{_esc(chan)} &middot; <a href="./">all queues</a>'
    return _cfg_form(_blocks_for(qc, None), f"{chan} settings", sub, msg)


async def channel_save(request):
    qc = _find_channel(int(request.match_info["channel_id"]))
    if qc is None:
        raise web.HTTPNotFound(text="Channel not found")
    chan, _ = _channel_label(qc)
    msg = await _cfg_save(request, _blocks_for(qc, None), chan)
    return await channel_form(request, msg)


async def queue_export(request):
    channel_id = int(request.match_info["channel_id"])
    qc, q = _find_queue(channel_id, request.match_info["name"])
    if q is None:
        raise web.HTTPNotFound(text="Queue not found")

    chan, guild = _channel_label(qc)
    out = [
        f"<h1>{_esc(q.name)} export</h1>",
        f'<p class="sub">{(_esc(guild) + " &rsaquo; ") if guild else ""}{_esc(chan)}'
        f' &middot; <a href="queue/{qc.id}/{_esc(q.name)}">back to config</a>'
        f' &middot; <a href="export/{qc.id}/{_esc(q.name)}/download">download .md</a></p>',
        '<p class="lede">Paste these into the target channel in order. Each block is'
        ' one Discord message, split to stay under the 2000 character limit.</p>',
    ]
    for i, (title, text) in enumerate(_export_blocks(qc, q)):
        out.append(
            f'<div class="exp"><div class="exp-h"><span>{_esc(title)}</span>'
            f'<button type="button" class="copy" data-i="{i}">Copy</button></div>'
            f'<pre id="b{i}">{_esc(text)}</pre></div>'
        )

    return web.Response(
        text=PAGE.format(title=f"{q.name} export", body="".join(out), base=BASE),
        content_type="text/html")


async def queue_export_download(request):
    channel_id = int(request.match_info["channel_id"])
    qc, q = _find_queue(channel_id, request.match_info["name"])
    if q is None:
        raise web.HTTPNotFound(text="Queue not found")

    return web.Response(
        text=_export_markdown(qc, q),
        content_type="text/markdown",
        headers={"Content-Disposition":
                 f'attachment; filename="{q.name}-setup.md"'},
    )


# ---------------------------------------------------------------- lifecycle

async def start():
    global _runner
    if _runner is not None:
        return

    app = web.Application()
    app.add_routes([
        web.get("/", index),
        web.get("/queue/{channel_id}/{name}", queue_form),
        web.post("/queue/{channel_id}/{name}", queue_save),
        web.get("/channel/{channel_id}", channel_form),
        web.post("/channel/{channel_id}", channel_save),
        web.get("/export/{channel_id}/{name}", queue_export),
        web.get("/export/{channel_id}/{name}/download", queue_export_download),
    ])

    try:
        _runner = web.AppRunner(app)
        await _runner.setup()
        await web.TCPSite(_runner, HOST, PORT).start()
        log.info(f"[webpanel] listening on http://{HOST}:{PORT}")
    except Exception:
        # Never take the bot down because the panel failed to bind.
        _runner = None
        log.error("[webpanel] failed to start:\n" + traceback.format_exc())


async def stop():
    global _runner
    if _runner is not None:
        await _runner.cleanup()
        _runner = None