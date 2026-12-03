"""Import channel-level daily YouTube Analytics revenue into the supplied workbook."""

from __future__ import annotations

import json
import os
import re
import shutil
import unicodedata
from copy import copy
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from urllib.parse import urlparse

from openpyxl import load_workbook


YEAR = 2026
MONTH = 11
CURRENCY = "USD"
SCOPES = [
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics-monetary.readonly",
]
CHANNEL_ID = re.compile(r"^UC[A-Za-z0-9_-]{22}$")


@dataclass(frozen=True)
class Channel:
    owner: str
    name: str
    expected_id: str | None
    handle: str | None


def norm_name(value: str) -> str:
    return unicodedata.normalize("NFKC", value or "").strip().casefold()


def parse_channel_link(value: str | None) -> tuple[str | None, str | None]:
    if not value:
        return None, None
    url = urlparse(value.strip())
    if url.hostname not in {"youtube.com", "www.youtube.com", "studio.youtube.com", "m.youtube.com"}:
        return None, None
    parts = url.path.strip("/").split("/")
    if len(parts) >= 2 and parts[0] == "channel" and CHANNEL_ID.fullmatch(parts[1]):
        return parts[1], None
    if parts and parts[0].startswith("@"):
        return None, parts[0]
    return None, None


def channels_from_schedule(book) -> list[Channel]:
    sheet = book["排期表"]
    channels = []
    owner = ""
    seen = set()
    for row in range(2, sheet.max_row + 1):
        if sheet.cell(row, 1).value:
            owner = str(sheet.cell(row, 1).value).strip()
        name = sheet.cell(row, 2).value
        if not isinstance(name, str) or not name.strip():
            continue
        name = name.strip()
        key = norm_name(name)
        if key in seen:
            raise ValueError(f"排期表中频道名重复：{name}，请先用频道 ID 区分。")
        seen.add(key)
        cid, handle = parse_channel_link(sheet.cell(row, 3).value)
        channels.append(Channel(owner, name, cid, handle))
    return channels


def november_columns(sheet, year: int = YEAR) -> dict[date, int]:
    found = {}
    for cell in sheet[1]:
        value = cell.value
        if isinstance(value, datetime):
            day = value.date()
        elif isinstance(value, date):
            day = value
        else:
            continue
        if day.year == year and day.month == MONTH:
            found[day] = cell.column
    expected = {date(year, MONTH, n) for n in range(1, 31)}
    if set(found) != expected:
        missing = sorted(expected - set(found))
        raise ValueError(f"每日频道收益页缺少 11 月日期列：{missing}")
    return found


def workbook_rows(book) -> dict[str, int]:
    sheet = book["每日频道收益"]
    rows = {}
    for row in range(2, sheet.max_row + 1):
        name = sheet.cell(row, 2).value
        if not isinstance(name, str) or not name.strip() or name.strip() == "合计":
            continue
        key = norm_name(name)
        if key in rows:
            raise ValueError(f"收益页频道名重复：{name}")
        rows[key] = row
    return rows


def _owner_groups(sheet) -> dict[str, tuple[int, int, int]]:
    result = {}
    start = 2
    for row in range(2, sheet.max_row + 1):
        if sheet.cell(row, 2).value != "合计":
            continue
        owner = sheet.cell(start, 1).value
        if owner:
            result[norm_name(str(owner))] = (start, row - 1, row)
        start = row + 1
    return result


def _copy_row_style(sheet, source: int, target: int, last_column: int) -> None:
    for col in range(1, last_column + 1):
        old, new = sheet.cell(source, col), sheet.cell(target, col)
        if old.has_style:
            new._style = copy(old._style)
        new.alignment = copy(old.alignment)
    sheet.row_dimensions[target].height = sheet.row_dimensions[source].height


def ensure_channel_rows(book, channels: list[Channel]) -> dict[str, int]:
    """Use reserved owner rows, then append; never shift existing cells or dates."""
    sheet = book["每日频道收益"]
    cols = november_columns(sheet)
    rows = workbook_rows(book)
    groups = _owner_groups(sheet)
    last_active = max((r for r in range(2, sheet.max_row + 1)
                       if sheet.cell(r, 2).value is not None), default=1)
    for channel in channels:
        key = norm_name(channel.name)
        if key in rows:
            continue
        group = groups.get(norm_name(channel.owner))
        target = None
        if group:
            for row in range(group[0], group[1] + 1):
                if sheet.cell(row, 2).value is None:
                    target = row
                    break
        if target is None:
            last_active += 1
            target = last_active
            _copy_row_style(sheet, 20, target, max(cols.values()))
            sheet.cell(target, 1, channel.owner)
        sheet.cell(target, 2, channel.name)
        rows[key] = target
    return rows


def parse_revenue_report(report: dict, year: int = YEAR) -> dict[date, Decimal]:
    headers = [item.get("name") for item in report.get("columnHeaders", [])]
    if "day" not in headers or "estimatedRevenue" not in headers:
        raise ValueError("Analytics 返回内容缺少 day 或 estimatedRevenue，未写入表格。")
    days = {}
    for row in report.get("rows", []):
        day = date.fromisoformat(str(row[headers.index("day")]))
        if day.year != year or day.month != MONTH or day in days:
            raise ValueError("Analytics 返回了范围外或重复日期，未写入表格。")
        money = Decimal(str(row[headers.index("estimatedRevenue")]))
        if not money.is_finite():
            raise ValueError("Analytics 返回了无效金额，未写入表格。")
        days[day] = money
    if not days:
        raise ValueError("Analytics 未返回任何 11 月收益行；无法判断是否真为零，未写入表格。")
    return days


def write_revenue(book, channel: Channel, days: dict[date, Decimal], rows: dict[str, int],
                  year: int = YEAR) -> None:
    sheet = book["每日频道收益"]
    row = rows[norm_name(channel.name)]
    for day, col in november_columns(sheet, year).items():
        if day not in days:
            continue
        value = days[day]
        cell = sheet.cell(row, col)
        cell.value = float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        cell.number_format = "0.00"


def refresh_totals(book, channels: list[Channel], rows: dict[str, int], year: int = YEAR) -> None:
    sheet = book["每日频道收益"]
    groups = _owner_groups(sheet)
    final_original_total = max((group[2] for group in groups.values()), default=1)
    for owner, (first, last, total_row) in groups.items():
        extra = sorted({rows[norm_name(ch.name)] for ch in channels
                        if norm_name(ch.owner) == owner and rows[norm_name(ch.name)] > final_original_total})
        for col in november_columns(sheet, year).values():
            letter = sheet.cell(1, col).column_letter
            refs = [f"{letter}{first}:{letter}{last}"] + [f"{letter}{r}" for r in extra]
            sheet.cell(total_row, col, f"=SUM({','.join(refs)})")
    if hasattr(book, "calculation"):
        book.calculation.fullCalcOnLoad = True
        book.calculation.forceFullCalc = True
        book.calculation.calcMode = "auto"


def save_atomic(book, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(".tmp.xlsx")
    book.save(temporary)
    # Validate that the final file is readable before replacing the prior result.
    check = load_workbook(temporary, read_only=False)
    check.close()
    if output.exists():
        shutil.copy2(output, output.with_suffix(".backup.xlsx"))
    os.replace(temporary, output)


def load_id_bindings(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {k: v for k, v in data.items() if isinstance(v, str) and CHANNEL_ID.fullmatch(v)}


def save_id_bindings(path: Path, bindings: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(bindings, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def expected_id(channel: Channel, bindings: dict[str, str]) -> str | None:
    return channel.expected_id or bindings.get(channel.name)


def auth_and_fetch(channel: Channel, client_secret: Path, tokens_dir: Path,
                   bindings: dict[str, str], interactive: bool, year: int = YEAR) -> tuple[str, dict[date, Decimal]]:
    """Authenticate, verify channel identity, then fetch one monthly daily report."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    target = expected_id(channel, bindings)
    token_path = tokens_dir / f"{target}.json" if target else None
    credentials = None
    if token_path and token_path.exists():
        try:
            credentials = Credentials.from_authorized_user_file(str(token_path), SCOPES)
            if not credentials.valid and credentials.expired and credentials.refresh_token:
                credentials.refresh(Request())
        except Exception:
            if not interactive:
                raise ValueError("该频道授权已失效，请选中该频道重新授权。")
            credentials = None
    if not credentials or not credentials.valid:
        if not interactive:
            raise ValueError("该频道尚未授权或授权已失效，请先单独授权。")
        if not client_secret.exists():
            raise FileNotFoundError("缺少 client_secret.json，请按使用说明创建桌面 OAuth 凭据。")
        flow = InstalledAppFlow.from_client_secrets_file(str(client_secret), SCOPES)
        credentials = flow.run_local_server(port=0, open_browser=True, prompt="select_account consent",
                                            success_message="授权完成，可以关闭此页面并返回收益程序。")

    youtube = build("youtube", "v3", credentials=credentials, cache_discovery=False)
    identity = youtube.channels().list(part="id,snippet", mine=True, maxResults=50).execute(num_retries=3)
    items = identity.get("items", [])
    if not items:
        raise ValueError("当前 Google 授权下未找到 YouTube 频道，请切换到该频道的账号或品牌账号。")
    if not target and channel.handle:
        handle_info = youtube.channels().list(part="id", forHandle=channel.handle).execute(num_retries=3)
        handle_items = handle_info.get("items", [])
        if handle_items:
            target = handle_items[0]["id"]
    if target:
        matching = [item for item in items if item.get("id") == target]
        if not matching:
            actual = ", ".join(f"{item.get('snippet', {}).get('title', '?')} ({item.get('id')})" for item in items)
            raise ValueError(f"授权频道与表格频道不符。目标：{channel.name} ({target})；实际：{actual}。未写入收益。")
        chosen = matching[0]
    else:
        matching = [item for item in items if norm_name(item.get("snippet", {}).get("title", "")) == norm_name(channel.name)]
        if len(matching) != 1:
            actual = ", ".join(f"{item.get('snippet', {}).get('title', '?')} ({item.get('id')})" for item in items)
            raise ValueError(f"表格没有该频道 ID，授权名称也无法唯一匹配“{channel.name}”。实际：{actual}。请在排期表填频道链接。")
        chosen = matching[0]
        target = chosen["id"]
    tokens_dir.mkdir(parents=True, exist_ok=True)
    token_path = tokens_dir / f"{target}.json"
    token_path.write_text(credentials.to_json(), encoding="utf-8")
    try:
        os.chmod(token_path, 0o600)
    except OSError:
        pass
    bindings[channel.name] = target
    analytics = build("youtubeAnalytics", "v2", credentials=credentials, cache_discovery=False)
    result = analytics.reports().query(
        ids=f"channel=={target}", startDate=f"{year}-11-01", endDate=f"{year}-11-30",
        metrics="estimatedRevenue", dimensions="day", currency=CURRENCY, sort="day"
    ).execute(num_retries=3)
    days = parse_revenue_report(result, year)
    return target, days
