"""Render cards on screens and clients that cannot draw them."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from .diff import diff_lines
from .values import _is_https

_MODE_FLAGS = {"driving": "d", "walking": "w", "transit": "r"}


def fallback_markdown(cards: list[dict[str, Any]]) -> str:
    """The cards as Markdown: what a phone that doesn't draw them, or another
    client reading the chat, shows instead."""
    parts = [_card_markdown(card) for card in cards]
    return "\n\n".join(part for part in parts if part)


def _card_markdown(card: dict[str, Any]) -> str:
    lines = []
    if card.get("title"):
        lines.append(f"### {_escape(card['title'])}")
    kind = card.get("type")
    if kind in _INFO_MARKDOWN:
        lines.extend(_INFO_MARKDOWN[kind](card))
        lines.extend(_actions_markdown(card.get("actions", [])))
        if card.get("source"):
            lines.append(f"_From {_sourced_name(card['source'])}_")
        return "\n\n".join(line for line in lines if line)
    for place in card["places"]:
        lines.append(_place_markdown(place))
    route = card.get("route")
    places = card["places"]
    # Normalized cards always name places in the list; a card from anywhere
    # else just loses its directions link.
    if route and not all(
        0 <= index < len(places) for index in (route.get("to", -1), route.get("from", 0))
    ):
        route = None
    if route:
        to = places[route["to"]]
        mode = route.get("mode", "driving")
        query = [("daddr", _maps_query(to))]
        if "from" in route:
            query.insert(0, ("saddr", _maps_query(places[route["from"]])))
        label = f"Directions to {_escape(to['name'])}"
        if mode in _MODE_FLAGS:
            # Apple Maps links have no cycling directions, so a cycling
            # route's link names no mode rather than the wrong one.
            query.append(("dirflg", _MODE_FLAGS[mode]))
            label += f" ({mode})"
        link = "https://maps.apple.com/?" + "&".join(
            f"{key}={quote(value, safe=',')}" for key, value in query
        )
        lines.append(f"[{label}]({link})")
    lines.extend(_actions_markdown(card.get("actions", [])))
    return "\n\n".join(line for line in lines if line)


def _place_markdown(place: dict[str, Any]) -> str:
    head = f"**{_escape(place['name'])}**"
    if place.get("address"):
        head += f" · {_escape(place['address'])}"
    lines = [head]
    facts = []
    rating = place.get("rating")
    if rating:
        text = f"★ {rating['value']:g}"
        if "count" in rating:
            text += f" ({rating['count']:,})"
        facts.append(f"{text} · {_sourced(rating)}")
    for key in ("hours", "price"):
        fact = place.get(key)
        if fact:
            facts.append(f"{_escape(fact['text'])} · {_sourced(fact)}")
    if facts:
        lines.append(" — ".join(facts))
    if place.get("note"):
        lines.append(f"_{_escape(place['note'])}_")
    lines.append(f"[Open in Apple Maps](https://maps.apple.com/?{_maps_params(place)})")
    return "  \n".join(lines)


def _stats_markdown(card: dict[str, Any]) -> list[str]:
    rows = []
    for stat in card["stats"]:
        row = f"- **{_escape(stat['label'])}:** {_escape(stat['value'])}"
        if stat.get("change"):
            row += f" ({_escape(stat['change'])})"
        if stat.get("detail"):
            row += f", {_escape(stat['detail'])}"
        rows.append(row)
    return ["\n".join(rows)]


def _chart_markdown(card: dict[str, Any]) -> list[str]:
    chart = card["chart"]
    unit = f" ({_escape(chart['unit'])})" if chart.get("unit") else ""
    names = [_escape(line.get("name", "Value")) + unit for line in chart["series"]]
    rows = ["| | " + " | ".join(names) + " |", "|---|" + "---|" * len(names)]
    for index, label in enumerate(chart["labels"]):
        values = " | ".join(_number(line["values"][index]) for line in chart["series"])
        rows.append(f"| {_escape(label)} | {values} |")
    return ["\n".join(rows)]


_CONDITIONS = {
    "clear": "Clear",
    "partly_cloudy": "Partly cloudy",
    "cloudy": "Cloudy",
    "fog": "Fog",
    "drizzle": "Drizzle",
    "rain": "Rain",
    "heavy_rain": "Heavy rain",
    "thunderstorm": "Thunderstorms",
    "snow": "Snow",
    "sleet": "Sleet",
    "wind": "Windy",
}


def _weather_markdown(card: dict[str, Any]) -> list[str]:
    weather = card["weather"]
    degree = "°" + weather["unit"]
    lines = []
    now = weather.get("now")
    if now:
        line = f"**{_number(now['temp'])}{degree}**, {_condition_name(now['condition'])}"
        if weather.get("place"):
            line = f"{_escape(weather['place'])}: {line}"
        if now.get("text"):
            line += f". {_escape(now['text'])}"
        lines.append(line)
    elif weather.get("place"):
        lines.append(f"**{_escape(weather['place'])}**")
    if weather.get("hours"):
        lines.append(
            " · ".join(
                f"{_escape(hour['time'])} {_number(hour['temp'])}{degree}{_condition(hour)}{_precip(hour)}"
                for hour in weather["hours"]
            )
        )
    if weather.get("days"):
        rows = []
        for day in weather["days"]:
            row = f"- **{_escape(day['day'])}:** {_number(day['low'])}\u2013{_number(day['high'])}{degree}"
            if day.get("condition"):
                row += f", {_condition_name(day['condition'])}"
            rows.append(row + _precip(day))
        lines.append("\n".join(rows))
    return lines


def _condition(entry: dict[str, Any]) -> str:
    condition = entry.get("condition")
    return f" {_condition_name(condition).lower()}" if condition else ""


def _condition_name(condition: str) -> str:
    return _CONDITIONS.get(condition) or _escape(condition)


def _precip(entry: dict[str, Any]) -> str:
    return f" ({entry['precip']}% chance of rain)" if entry.get("precip") else ""


def _comparison_markdown(card: dict[str, Any]) -> list[str]:
    parts = []
    for option in card["options"]:
        head = f"**{_escape(option['name'])}**"
        if option.get("recommended"):
            head += " (recommended)"
        lines = [head]
        if option.get("summary"):
            lines.append(_escape(option["summary"]))
        lines.extend(
            f"{_escape(fact['label'])}: {_escape(fact['value'])}"
            for fact in option.get("facts", [])
        )
        lines.extend(f"+ {_escape(pro)}" for pro in option.get("pros", []))
        lines.extend(f"\u2212 {_escape(con)}" for con in option.get("cons", []))
        parts.append("  \n".join(lines))
    return parts


def _steps_markdown(card: dict[str, Any]) -> list[str]:
    parts = []
    if card.get("needs"):
        parts.append("\n".join(f"- {_escape(need)}" for need in card["needs"]))
    rows = []
    for number, step in enumerate(card["steps"], start=1):
        row = f"{number}. {_escape(step['text'])}"
        if step.get("timer"):
            row += f" ({_duration(step['timer'])})"
        rows.append(row)
    parts.append("\n".join(rows))
    return parts


def _duration(seconds: int) -> str:
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    parts = [
        f"{hours} h" if hours else "",
        f"{minutes} min" if minutes else "",
        f"{seconds} s" if seconds else "",
    ]
    return " ".join(part for part in parts if part)


def _number(value: float) -> str:
    """Plain digits, never an exponent: up to four decimals, trailing zeros dropped."""
    text = f"{value:,.4f}".rstrip("0").rstrip(".")
    if text in ("0", "-0") and value:
        # Too small for four decimals: as many as it takes.
        text = f"{value:.12f}".rstrip("0")
    return "0" if text in ("-0", "") else text


def _media_markdown(card: dict[str, Any]) -> list[str]:
    rows = []
    for item in card["media"]:
        name = _escape(item.get("title") or _MEDIA_KINDS[item["kind"]])
        row = f"- [{name}]({item['url']})"
        if item.get("by"):
            row += f" · {_escape(item['by'])}"
        if item.get("duration"):
            row += f" ({_duration(item['duration'])})"
        if item.get("caption"):
            row += f": {_escape(item['caption'])}"
        rows.append(row)
    return ["\n".join(rows)]


_MEDIA_KINDS = {"image": "Photo", "video": "Video", "audio": "Audio"}


def _contact_markdown(card: dict[str, Any]) -> list[str]:
    parts = []
    for person in card["people"]:
        head = f"**{_escape(person['name'])}**"
        if person.get("detail"):
            head += f" · {_escape(person['detail'])}"
        lines = [head]
        lines.extend(
            _escape(person[key]) for key in ("phone", "email", "address") if person.get(key)
        )
        if person.get("url"):
            lines.append(f"[Website]({person['url']})")
        if person.get("note"):
            lines.append(f"_{_escape(person['note'])}_")
        if person.get("message"):
            lines.append(f"Text to send: {_escape(person['message'])}")
        parts.append("  \n".join(lines))
    return parts


_PHASES = {"waiting": "Not started", "active": "", "done": "Done", "problem": "Problem"}


def _status_markdown(card: dict[str, Any]) -> list[str]:
    status = card["status"]
    head = f"**{_escape(status['state'])}**"
    phase = _PHASES.get(status.get("phase", "active"), "")
    if phase and phase.lower() != status["state"].lower():
        head += f" ({phase})"
    facts = []
    if "progress" in status:
        # Done is complete, as Conduit draws it, whatever was last reported.
        facts.append(
            f"{100 if status.get('phase') == 'done' else round(status['progress'] * 100)}%"
        )
    if status.get("eta"):
        facts.append(_escape(status["eta"]))
    if facts:
        head += " · " + " · ".join(facts)
    lines = [head]
    if status.get("detail"):
        lines.append(_escape(status["detail"]))
    if status.get("milestones"):
        lines.append(
            " → ".join(
                ("✓ " if stage.get("done") else "") + _escape(stage["label"])
                for stage in status["milestones"]
            )
        )
    return ["  \n".join(lines)]


def _table_markdown(card: dict[str, Any]) -> list[str]:
    table = card["table"]
    rows = [
        "| " + " | ".join(_escape(name) for name in table["columns"]) + " |",
        "|" + "---|" * len(table["columns"]),
    ]
    rows.extend("| " + " | ".join(_escape(cell) for cell in row) + " |" for row in table["rows"])
    return ["\n".join(rows)]


def _timeline_markdown(card: dict[str, Any]) -> list[str]:
    parts = []
    for day in card["timeline"]:
        head = f"**{_escape(day['label'])}**"
        if day.get("title"):
            head += f" · {_escape(day['title'])}"
        rows = [head]
        for stop in day["stops"]:
            row = "- "
            if stop.get("time"):
                row += f"{_escape(stop['time'])}: "
            row += _escape(stop["text"])
            if stop.get("place"):
                row += f" ([{_escape(stop['place'])}](https://maps.apple.com/?q={quote(stop['place'], safe=',')}))"
            if stop.get("note"):
                row += f". _{_escape(stop['note'])}_"
            rows.append(row)
        parts.append("\n".join(rows))
    return parts


def _checklist_markdown(card: dict[str, Any]) -> list[str]:
    parts: list[str] = []
    rows: list[str] = []
    group = None
    for item in card["checklist"]:
        if item.get("group") != group:
            if rows:
                parts.append("\n".join(rows))
            group = item.get("group")
            rows = [f"**{_escape(group)}**"] if group else []
        rows.append(f"- [ ] {_escape(item['text'])}")
    if rows:
        parts.append("\n".join(rows))
    return parts


def _list_markdown(card: dict[str, Any]) -> list[str]:
    rows = []
    for number, item in enumerate(card["list"], start=1):
        name = _escape(item["title"])
        if item.get("url"):
            name = f"[{name}]({item['url']})"
        row = f"{number}. **{name}**" if card.get("ranked") else f"- **{name}**"
        if item.get("value"):
            row += f" · {_escape(item['value'])}"
        if item.get("detail"):
            row += f": {_escape(item['detail'])}"
        rows.append(row)
    return ["\n".join(rows)]


def _progress_markdown(card: dict[str, Any]) -> list[str]:
    rows = []
    for item in card["progress"]:
        unit = f" {_escape(item['unit'])}" if item.get("unit") else ""
        share = round(min(item["value"] / item["goal"], 1) * 100)
        rows.append(
            f"- **{_escape(item['label'])}:** {_number(item['value'])} of {_number(item['goal'])}{unit} "
            f"({share}%)"
        )
    return ["\n".join(rows)]


_TONES = {"tip": "Tip", "note": "Note", "warning": "Warning"}


def _callout_markdown(card: dict[str, Any]) -> list[str]:
    callout = card["callout"]
    return [f"> **{_TONES[callout.get('tone', 'note')]}:** {_escape(callout['text'])}"]


# How many files and lines a diff's Markdown shows, so a reply stays a reply.
MARKDOWN_DIFF_FILES = 20
MARKDOWN_DIFF_LINES = 40
# What the diff's Markdown holds at most, so a card's Markdown limit never
# cuts it inside its fence.
MARKDOWN_DIFF_CHARS = 6000
_DIFF_STATUS = {"added": " (new)", "deleted": " (deleted)", "renamed": "", "modified": ""}


def _diff_markdown(card: dict[str, Any]) -> list[str]:
    diff = card["diff"]
    files = diff["files"]
    count = len(files) + diff.get("more_files", 0)
    parts = [
        f"**+{diff['added']:,} \u2212{diff['removed']:,}** in {count:,} file{'s' if count != 1 else ''}"
    ]
    rows = []
    for file in files[:MARKDOWN_DIFF_FILES]:
        name = _escape(file["path"])
        if file["status"] == "renamed" and file.get("old_path"):
            name = f"{_escape(file['old_path'])} \u2192 {name}"
        row = f"- {name}{_DIFF_STATUS[file['status']]}"
        if file.get("binary"):
            row += " · binary"
        elif file["added"] or file["removed"]:
            row += f" · +{file['added']:,} \u2212{file['removed']:,}"
        elif file["status"] == "renamed":
            row += " · renamed"
        rows.append(row)
    more = count - min(len(files), MARKDOWN_DIFF_FILES)
    if more:
        rows.append(f"- and {more:,} more file{'s' if more != 1 else ''}")
    parts.append("\n".join(rows))
    body: list[str] = []
    left = MARKDOWN_DIFF_LINES
    room = MARKDOWN_DIFF_CHARS - sum(len(part) + 2 for part in parts) - 40
    total = diff_lines(diff)
    shown_lines = 0
    for file in files:
        if left <= 0 or not file.get("hunks"):
            continue
        old = file.get("old_path", file["path"])
        heads = [
            "--- /dev/null" if file["status"] == "added" else f"--- a/{old}",
            "+++ /dev/null" if file["status"] == "deleted" else f"+++ b/{file['path']}",
        ]
        for hunk in file["hunks"]:
            if left <= 0:
                break
            shown = []
            used = sum(len(line) + 1 for line in heads) + len(hunk.get("context") or "") + 40
            full = False
            for line in hunk["lines"][:left]:
                if used + len(line) + 1 > room:
                    full = True
                    break
                shown.append(line)
                used += len(line) + 1
            if not shown:
                left = 0
                break
            olds = sum(1 for line in shown if line[0] != "+")
            news = sum(1 for line in shown if line[0] != "-")
            head = f"@@ -{hunk['old_start']},{olds} +{hunk['new_start']},{news} @@"
            body.extend(heads)
            heads = []
            body.append(f"{head} {hunk['context']}" if hunk.get("context") else head)
            body.extend(shown)
            room -= used
            left = 0 if full else left - len(shown)
            shown_lines += len(shown)
    if body:
        fence = "`" * max(
            3, 1 + max((len(run) for run in re.findall(r"`+", "\n".join(body))), default=0)
        )
        parts.append(f"{fence}diff\n" + "\n".join(body) + f"\n{fence}")
        hidden = total - shown_lines
        if hidden > 0:
            parts.append(f"_\u2026 {hidden:,} more line{'s' if hidden != 1 else ''}_")
    return parts


def _composed_markdown(card: dict[str, Any]) -> list[str]:
    parts = []
    for section in card["sections"]:
        rows = [
            row
            for row in (
                _element_markdown(element)
                for element in section["items"]
                if element["kind"] != "button"
            )
            if row
        ]
        if rows:
            parts.append(("  \n" if section.get("layout") != "row" else " · ").join(rows))
    buttons = [
        element
        for section in card["sections"]
        for element in section["items"]
        if element["kind"] == "button"
    ]
    return parts + _actions_markdown(buttons)


def _element_markdown(element: dict[str, Any]) -> str:
    kind = element["kind"]
    if kind == "text":
        text = _escape(element["text"])
        role = element.get("role", "body")
        if role == "heading":
            return f"**{text}**"
        if role == "caption":
            return f"_{text}_"
        if role == "mono":
            fence = "`" * (
                1 + max((len(run) for run in re.findall(r"`+", element["text"])), default=0)
            )
            return f"{fence} {element['text']} {fence}"
        return text
    if kind == "metric":
        row = f"**{_escape(element['value'])}**"
        if element.get("label"):
            row = f"{_escape(element['label'])}: {row}"
        if element.get("change"):
            row += f" ({_escape(element['change'])})"
        return row
    if kind == "badge":
        return f"[{_escape(element['text'])}]"
    if kind == "image":
        return f"![{_escape(element.get('label', ''))}]({element['url']})"
    if kind == "progress":
        share = f"{round(element['progress'] * 100)}%"
        return f"{_escape(element['label'])}: {share}" if element.get("label") else share
    if kind == "divider":
        return "\u2014"
    if kind == "field":
        name = _escape(element.get("label") or element["id"])
        value = element.get("value")
        if element["input"] == "choice":
            options = " / ".join(_escape(option) for option in element["options"])
            return (
                f"**{name}:** {_escape(value)} ({options})" if value else f"**{name}:** {options}"
            )
        return f"**{name}:** {_escape(value)}" if value else f"**{name}:**"
    return ""


def _actions_markdown(buttons: list[dict[str, Any]]) -> list[str]:
    """Buttons as Markdown: a link opens, text to copy shows, and what a tap
    or a message would say is a reply the user can type instead."""
    rows = []
    replies = []
    for button in buttons:
        label = _escape(button["label"])
        action = button["action"]
        if action == "open":
            if _is_https(button["target"]):
                rows.append(f"[{label}]({button['target']})")
            else:
                rows.append(f"{label}: {_escape(button['target'])}")
        elif action == "copy":
            rows.append(f"{label}: {_escape(button['target'])}")
        elif action == "send":
            replies.append(_escape(button["target"]))
        else:
            replies.append(label)
    if replies:
        rows.append("Reply " + " or ".join(f"_{reply}_" for reply in replies))
    return ["  \n".join(rows)] if rows else []


_MARK_WORDS = {"approve": "approved", "skip": "skipped"}


def _review_markdown(card: dict[str, Any]) -> list[str]:
    """The decisions and their options, for where the review can't be drawn:
    marking happens in Conduit."""
    review = card["review"]
    parts = [f"_Round {review['round']}_" if review["round"] > 1 else ""]
    for decision in review["decisions"]:
        head = f"**{_escape(decision['title'])}**"
        if decision.get("text"):
            head += f": {_escape(decision['text'])}"
        options = []
        for option in decision["options"]:
            line = f"{_escape(option['id'])} · {_escape(option['label'])}"
            if option["kind"] == "image":
                line = f"[{line}]({option['url']})"
            if option.get("recommended"):
                line += " (recommended)"
            if option.get("text"):
                line += f": {_escape(option['text'])}"
            options.append(f"- {line}")
        parts.append(head + "\n" + "\n".join(options))
    for entry in review.get("settled", []):
        choice = f": {_escape(entry['choice'])}" if entry.get("choice") else ""
        parts.append(f"_{_escape(entry['title'])}{choice}, {_MARK_WORDS[entry['mark']]} earlier_")
    parts.append("_Marking these takes a Conduit chat: ask there to see the options._")
    return parts


_INFO_MARKDOWN = {
    "review": _review_markdown,
    "composed": _composed_markdown,
    "diff": _diff_markdown,
    "stats": _stats_markdown,
    "chart": _chart_markdown,
    "weather": _weather_markdown,
    "comparison": _comparison_markdown,
    "steps": _steps_markdown,
    "media": _media_markdown,
    "contact": _contact_markdown,
    "status": _status_markdown,
    "table": _table_markdown,
    "timeline": _timeline_markdown,
    "checklist": _checklist_markdown,
    "list": _list_markdown,
    "progress": _progress_markdown,
    "callout": _callout_markdown,
}


def _sourced_name(source: dict[str, Any]) -> str:
    name = _escape(source["name"])
    return f"[{name}]({source['url']})" if source.get("url") else name


def _sourced(fact: dict[str, Any]) -> str:
    source = _escape(fact["source"])
    return f"[{source}]({fact['url']})" if fact.get("url") else source


def _maps_query(place: dict[str, Any]) -> str:
    if "lat" in place and "lon" in place:
        return f"{place['lat']:.6f},{place['lon']:.6f}"
    return ", ".join(part for part in (place["name"], place.get("address")) if part)


def _maps_params(place: dict[str, Any]) -> str:
    params = [("q", place["name"])]
    if "lat" in place and "lon" in place:
        params.append(("ll", f"{place['lat']:.6f},{place['lon']:.6f}"))
    elif place.get("address"):
        params.append(("address", place["address"]))
    return "&".join(f"{key}={quote(value, safe=',')}" for key, value in params)


# A backslash and brackets are written as character references, never
# backslash-escaped: Hermes Desktop turns `\(…\)` and `\[…\]` into math
# before it parses Markdown, so a title with two bracketed parts showed the
# span between them as KaTeX (notifier#1192). CommonMark decodes a reference
# as plain text, so with no literal backslash or bracket left none of that
# can match. A dollar is escaped, which every math reader here (Hermes
# Desktop's remark-math, Conduit's InlineMath and replyMath) takes as text.
_ENTITIES = {c: f"&#{ord(c)};" for c in "\\[]"}


def _escape(text: str) -> str:
    return re.sub(
        r"([`*_<>|$])|([\\\[\]])",
        lambda m: "\\" + m.group(1) if m.group(1) else _ENTITIES[m.group(2)],
        text,
    )


def open_fence(text: str) -> str | None:
    """The code fence a Markdown text leaves open at its end, if any; a
    composed card's mono element (inline code fenced on its own line, opened
    and closed there) is no fence. The tap note's clip and the answer's
    (present_store.clip_markdown) both read it."""
    fence = None
    for line in text.split("\n"):
        run = re.match(r"`{3,}", line)
        if not run:
            continue
        rest = line[len(run.group()) :]
        if fence is None:
            if not (rest.strip() and rest.rstrip().endswith(run.group())):
                fence = run.group()
        elif run.group() == fence and not rest.strip():
            fence = None
    return fence
