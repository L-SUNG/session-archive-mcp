"""Turn storage.dashboard() data into display values and SVG line-chart geometry."""
import math

WIDTH, HEIGHT = 720, 240
LEFT, RIGHT, TOP, BOTTOM = 62, 70, 14, 30
LABEL_GAP = 16


def human_bytes(value):
    value = float(value or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" or value == int(value) else f"{value:.1f} {unit}"
        value /= 1024


def nice_ceiling(value):
    """Round a byte count up to 1, 2, 4, 5 or 10 × a power of ten in its display unit (B/KB/MB),
    so the half-way gridline also lands on a whole label."""
    if value <= 0:
        return 1024
    unit = 1
    while value / unit >= 1024 and unit < 1024 ** 3:
        unit *= 1024
    scaled = value / unit
    exponent = 10 ** math.floor(math.log10(scaled))
    for factor in (1, 2, 4, 5, 10):
        if scaled <= factor * exponent:
            return factor * exponent * unit


def spread(positions, low, high, gap=LABEL_GAP):
    """Nudge end-label y positions apart so no two sit closer than `gap`, inside [low, high]."""
    order = sorted(range(len(positions)), key=lambda i: positions[i])
    placed = [positions[i] for i in order]
    for i in range(1, len(placed)):
        placed[i] = max(placed[i], placed[i - 1] + gap)
    overflow = placed[-1] - high if placed else 0
    if overflow > 0:
        placed = [y - overflow for y in placed]
    placed = [max(low, y) for y in placed]
    result = [0] * len(positions)
    for i, y in zip(order, placed):
        result[i] = y
    return result


def nice_count(value):
    """Smallest even 'nice' integer >= value, so the half-way gridline is a whole count too."""
    for top in (2, 4, 6, 10, 20, 40, 60, 100, 200, 400, 600, 1000):
        if value <= top:
            return top
    return int(math.ceil(value / 1000) * 1000)


def line_chart(key, title, note, data, measure="bytes"):
    """One chart, one series per repository, sharing the chart's y-scale. measure: 'bytes' or 'count'."""
    local = lambda moment: moment.astimezone()
    counting = measure == "count"
    amount = (lambda b: b["messages"]) if counting else (lambda b: b["bytes"])
    show = (lambda n: f"{n:,}건") if counting else human_bytes
    other = {"Claude": "GPT", "GPT": "Claude"}
    repos = data["repos"]
    count = len(repos[0][key]["buckets"]) if repos else 0
    plot_w, plot_h = WIDTH - LEFT - RIGHT, HEIGHT - TOP - BOTTOM
    baseline = TOP + plot_h
    peak = max((amount(b) for r in repos for b in r[key]["buckets"]), default=0)
    top = nice_count(peak) if counting else nice_ceiling(peak)
    xs = [LEFT + plot_w * i / max(1, count - 1) for i in range(count)]
    times = [(local(b["start"]), local(b["start"] + data["step"])) for b in repos[0][key]["buckets"]] if repos else []
    series = []
    for repo in repos:
        values = []
        for b in repo[key]["buckets"]:
            text = show(amount(b)) if counting else f"{human_bytes(b['bytes'])} · 메시지 {b['messages']:,}개"
            values.append(dict(y=round(baseline - plot_h * amount(b) / top, 1), messages=b["messages"],
                               size=show(amount(b)), text=text))
        total = repo[key]
        series.append(dict(name=f"{repo['app']} → {other.get(repo['app'], '?')}" if counting else repo["app"],
                           end=repo["app"], cls="s-" + repo["app"].lower(), values=values,
                           points=" ".join(f"{x:.1f},{v['y']}" for x, v in zip(xs, values)),
                           end_y=values[-1]["y"] if values else baseline,
                           messages=total["messages"], size=show(amount(total)),
                           summary=show(total["messages"]) if counting
                           else f"메시지 {total['messages']:,}개 · {human_bytes(total['bytes'])}"))
    for s, y in zip(series, spread([s["end_y"] for s in series], TOP + 4, baseline)):
        s["label_y"] = y + 4
    labels = [dict(x=x, text=f"{start:%H:%M}") for x, (start, _) in zip(xs, times) if start.minute == 0]
    columns = [f"{s['name']} 요청" for s in series] if counting else         [label for s in series for label in (f"{s['name']} 메시지", f"{s['name']} 용량")]
    rows = []
    for i, (start, end) in enumerate(times):
        cells = []
        for s in series:
            value = s["values"][i]
            cells += [value["size"]] if counting else [f"{value['messages']:,}", value["size"]]
        rows.append(dict(span=f"{start:%H:%M}–{end:%H:%M}", cells=cells))
    payload = dict(xs=[round(x, 1) for x in xs], spans=[r["span"] for r in rows],
                   series=[dict(name=s["name"], cls=s["cls"], values=s["values"]) for s in series])
    return dict(key=key, title=title, note=note, measure=measure, series=series, labels=labels, columns=columns,
                rows=rows[::-1], payload=payload,
                ticks=[dict(y=baseline - plot_h * f, label=show(int(top * f)) if counting else human_bytes(top * f))
                       for f in (0, .5, 1)])


def build(data):
    since = data["logging_since"]
    local = lambda moment: moment.astimezone()
    stores = [dict(app=r["app"], pc=r["pc"], size=human_bytes(r["bytes"]), messages=r["messages"],
                   sessions=r["sessions"], share=round(100 * r["bytes"] / max(1, sum(x["bytes"] for x in data["repos"]))))
              for r in data["repos"]]
    charts = [line_chart("talked", "대화량", "메시지를 쓴 시각 기준 · 포크로 복사된 같은 메시지는 한 번만 셉니다", data),
              line_chart("collected", "수집량", "보관함이 가져온 시각 기준", data),
              line_chart("requested", "요청량", "세션 간 검토 요청을 보낸 시각 기준 · 보낸 앱 → 받은 앱", data, measure="count")]
    index = data.get("index_bytes") or {}
    index_total = sum(index.values())
    search_index = dict(size=human_bytes(index_total), terms=human_bytes(index.get("message_terms", 0)),
                        literals=human_bytes(index.get("message_literals", 0)),
                        morphs=human_bytes(index.get("message_morphs", 0)),
                        share=round(100 * index_total / max(1, data["file_bytes"])))
    return dict(file_size=human_bytes(data["file_bytes"]), search_index=search_index, stores=stores, charts=charts,
                span=f"{local(data['start']):%H:%M} – {local(data['end']):%H:%M}",
                width=WIDTH, height=HEIGHT, left=LEFT, right=WIDTH - RIGHT, top=TOP,
                baseline=HEIGHT - BOTTOM, label_y=HEIGHT - 9, end_x=WIDTH - RIGHT + 8,
                partial=since is not None and since > data["start"],
                logging_since=f"{local(since):%m-%d %H:%M}" if since else None)
