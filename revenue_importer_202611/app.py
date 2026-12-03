"""Desktop UI for importing November daily revenue from authorized channels."""

from __future__ import annotations

import csv
import queue
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from openpyxl import load_workbook

from revenue_core import (
    YEAR, auth_and_fetch, channels_from_schedule, ensure_channel_rows,
    expected_id, load_id_bindings, parse_revenue_report, refresh_totals, save_atomic,
    save_id_bindings, write_revenue,
)
from remote_client import RemoteClient


ROOT = Path(__file__).resolve().parent
DEFAULT_BOOK = ROOT / "input" / "YouTube排期表 - 杭州.xlsx"
CLIENT_SECRET = ROOT / "client_secret.json"
TOKENS_DIR = ROOT / "tokens"
BINDINGS_FILE = ROOT / "channel_ids.json"
LOG_FILE = ROOT / "output" / "导入记录.csv"


class RevenueApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("YouTube 频道每日收益导入 · 2026 年 11 月")
        root.geometry("1180x720")
        self.events = queue.Queue()
        self.busy = False
        self.source = DEFAULT_BOOK if DEFAULT_BOOK.exists() else None
        self.output = (ROOT / "output" / "YouTube排期表_2026年11月收益.xlsx") if self.source else None
        self.channels = []
        self.bindings = load_id_bindings(BINDINGS_FILE)
        self.remote_client = None
        self.remote_authorized = set()
        self._build_ui()
        if self.source:
            self.reload()
        else:
            root.after(250, self.choose_book)
        root.after(100, self._drain)

    def _build_ui(self):
        top = ttk.Frame(self.root, padding=12)
        top.pack(fill="x")
        ttk.Label(top, text="源表格：").pack(side="left")
        self.path_var = tk.StringVar(value=str(self.source) if self.source else "请点击“选择表格”，指定最新版 Excel")
        ttk.Entry(top, textvariable=self.path_var, state="readonly").pack(side="left", fill="x", expand=True)
        ttk.Button(top, text="选择表格", command=self.choose_book).pack(side="left", padx=8)

        line = ttk.Frame(self.root, padding=(12, 0, 12, 8))
        line.pack(fill="x")
        self.output_var = tk.StringVar(value=f"输出：{self.output}" if self.output else "输出：选择表格后确定")
        ttk.Label(line, textvariable=self.output_var).pack(side="left")

        cols = ("owner", "name", "target", "auth", "row")
        self.tree = ttk.Treeview(self.root, columns=cols, show="headings", selectmode="extended", height=20)
        for key, title, width in [("owner", "负责人", 100), ("name", "频道名称", 290),
                                  ("target", "频道 ID / @账号", 260), ("auth", "授权", 110),
                                  ("row", "收益页行", 85)]:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, stretch=(key == "name"))
        scroll = ttk.Scrollbar(self.root, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(fill="both", expand=True, side="left", padx=(12, 0))
        scroll.pack(fill="y", side="left")

        right = ttk.Frame(self.root, padding=(10, 0, 12, 0))
        right.pack(fill="y", side="right")
        self.buttons = []
        for label, action in [
            ("生成选中频道的远程授权链接", self.create_remote_invite),
            ("刷新远程授权状态", self.refresh_remote_status),
            ("从远程授权更新收益", self.update_remote),
            ("授权并更新选中频道", self.update_selected),
            ("更新全部已授权频道", self.update_authorized),
            ("逐个授权并更新全部", self.update_all),
            ("刷新频道列表", self.reload),
        ]:
            button = ttk.Button(right, text=label, command=action)
            button.pack(fill="x", pady=5)
            self.buttons.append(button)
        ttk.Label(right, text="远程授权：管理员输入服务地址和密钥\n仅把生成的链接发给频道负责人\n本机授权：使用 client_secret.json", justify="left").pack(anchor="w", pady=15)

        bottom = ttk.Frame(self.root, padding=12)
        bottom.pack(side="bottom", fill="x")
        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(bottom, textvariable=self.status_var).pack(anchor="w")
        self.log = tk.Text(bottom, height=9, wrap="word", state="disabled")
        self.log.pack(fill="x")

    def choose_book(self):
        path = filedialog.askopenfilename(title="选择排期表 Excel", filetypes=[("Excel 文件", "*.xlsx")])
        if not path:
            return
        self.source = Path(path)
        if self.source == DEFAULT_BOOK:
            self.output = ROOT / "output" / "YouTube排期表_2026年11月收益.xlsx"
        else:
            self.output = self.source.with_name(self.source.stem + "_2026年11月收益.xlsx")
        self.path_var.set(str(self.source))
        self.output_var.set(f"输出：{self.output}")
        self.reload()

    def reload(self):
        if self.busy:
            return
        if not self.source:
            self.status_var.set("请先选择最新版排期表 Excel")
            return
        try:
            book = load_workbook(self.output if self.output.exists() else self.source)
            try:
                self.channels = channels_from_schedule(book)
                from revenue_core import november_columns, workbook_rows, norm_name
                november_columns(book["每日频道收益"])
                rows = workbook_rows(book)
            finally:
                book.close()
            self.bindings = load_id_bindings(BINDINGS_FILE)
            for item in self.tree.get_children():
                self.tree.delete(item)
            for index, channel in enumerate(self.channels):
                cid = expected_id(channel, self.bindings)
                authorized = bool(cid and (TOKENS_DIR / f"{cid}.json").exists())
                state = ("远程已授权" if cid in self.remote_authorized else
                         "本机已授权" if authorized else "待授权")
                self.tree.insert("", "end", iid=str(index), values=(
                    channel.owner, channel.name, cid or channel.handle or "缺少链接，按名称核验",
                    state, rows.get(norm_name(channel.name), "待补行")))
            self.status_var.set(f"发现 {len(self.channels)} 个频道；11 月 1—30 日，币种 USD")
        except Exception as exc:
            messagebox.showerror("无法读取表格", str(exc))

    def update_selected(self):
        indexes = [int(i) for i in self.tree.selection()]
        if not indexes:
            messagebox.showinfo("选择频道", "请先在列表中选中一个或多个频道。")
            return
        self._start([self.channels[i] for i in indexes], interactive=True)

    def update_authorized(self):
        targets = [c for c in self.channels if (cid := expected_id(c, self.bindings))
                   and (TOKENS_DIR / f"{cid}.json").exists()]
        if not targets:
            messagebox.showinfo("未找到授权", "请先授权至少一个频道。")
            return
        self._start(targets, interactive=False)

    def update_all(self):
        if not self.channels:
            messagebox.showinfo("选择表格", "请先选择最新版排期表 Excel。")
            return
        if not messagebox.askyesno("逐个授权", f"将依次处理 {len(self.channels)} 个频道。未授权的频道会逐个打开 Google 授权页，继续吗？"):
            return
        self._start(self.channels, interactive=True)

    def _get_remote_client(self):
        if self.remote_client:
            return self.remote_client
        url = simpledialog.askstring("远程授权服务", "输入 HTTPS 授权服务根地址：", parent=self.root)
        if not url:
            return None
        key = simpledialog.askstring("管理员密钥", "输入 ADMIN_API_KEY（不会显示在授权页面）：", show="*", parent=self.root)
        if not key:
            return None
        try:
            self.remote_client = RemoteClient(url.strip(), key.strip())
        except ValueError as exc:
            messagebox.showerror("配置错误", str(exc))
        return self.remote_client

    def _selected_or_all(self):
        indexes = [int(i) for i in self.tree.selection()]
        return [self.channels[i] for i in indexes] if indexes else self.channels

    def create_remote_invite(self):
        indexes = [int(i) for i in self.tree.selection()]
        if not indexes:
            messagebox.showinfo("选择频道", "请选中要交给同一个人授权的一个或多个频道。")
            return
        client = self._get_remote_client()
        if not client:
            return
        channels = [self.channels[i] for i in indexes]
        missing = [ch.name for ch in channels if not expected_id(ch, self.bindings)]
        if missing:
            messagebox.showerror("缺少频道 ID", "请先在排期表 C 列填写以下频道的 UC... 链接：\n" + "\n".join(missing))
            return
        self._remote_start(self._invite_worker, channels, client)

    def refresh_remote_status(self):
        client = self._get_remote_client()
        if client and self.channels:
            self._remote_start(self._status_worker, client)

    def update_remote(self):
        client = self._get_remote_client()
        if not client:
            return
        if not self.channels:
            messagebox.showinfo("选择表格", "请先选择最新版 Excel。")
            return
        self._remote_start(self._remote_worker, self._selected_or_all(), client)

    def _remote_start(self, func, *args):
        if self.busy:
            return
        self.busy = True
        for button in self.buttons:
            button.configure(state="disabled")
        threading.Thread(target=func, args=args, daemon=True).start()

    def _invite_worker(self, channels, client):
        try:
            link = client.create_invite([(expected_id(ch, self.bindings), ch.name) for ch in channels])
            self.events.put(("link", link))
            self.events.put(("done", f"已生成 {len(channels)} 个频道的远程授权链接。"))
        except Exception as exc:
            self.events.put(("done", f"生成链接失败：{exc}"))

    def _status_worker(self, client):
        try:
            ids = [cid for ch in self.channels if (cid := expected_id(ch, self.bindings))]
            authorized = client.authorized_ids(ids)
            self.events.put(("remote_status", authorized))
            self.events.put(("done", f"远程已授权 {len(authorized)} / {len(ids)} 个有 ID 的频道。"))
        except Exception as exc:
            self.events.put(("done", f"读取远程状态失败：{exc}"))

    def _remote_worker(self, channels, client):
        successes = failures = 0
        try:
            source = self.output if self.output.exists() else self.source
            book = load_workbook(source)
            try:
                all_channels = channels_from_schedule(book)
                rows = ensure_channel_rows(book, all_channels)
                for position, channel in enumerate(channels, 1):
                    self.events.put(("status", f"{position}/{len(channels)} 正在远程读取：{channel.name}"))
                    cid = expected_id(channel, self.bindings)
                    try:
                        if not cid:
                            raise ValueError("排期表缺少该频道 UC... ID，请先补频道链接。")
                        report = client.revenue(cid)
                        days = parse_revenue_report(report)
                        write_revenue(book, channel, days, rows)
                        refresh_totals(book, all_channels, rows)
                        save_atomic(book, self.output)
                        successes += 1
                        self.events.put(("log", f"远程成功：{channel.name}（{cid}），写入 {len(days)} 天。"))
                        self._record(channel.name, cid, "远程成功", len(days), "")
                    except Exception as exc:
                        failures += 1
                        self.events.put(("log", f"远程跳过：{channel.name}：{exc}"))
                        self._record(channel.name, cid or "", "远程失败", 0, str(exc))
            finally:
                book.close()
        except Exception as exc:
            failures += 1
            self.events.put(("log", f"工作簿处理失败：{exc}"))
        self.events.put(("done", f"远程更新完成：成功 {successes} 个，未更新 {failures} 个。输出：{self.output}"))

    def _show_link(self, link: str):
        window = tk.Toplevel(self.root)
        window.title("分享此授权链接")
        window.geometry("740x170")
        window.transient(self.root)
        ttk.Label(window, text="只把此链接发给对应频道负责人；他们不会看到收益表格。", padding=12).pack(anchor="w")
        entry = ttk.Entry(window)
        entry.insert(0, link)
        entry.configure(state="readonly")
        entry.pack(fill="x", padx=12)
        def copy_link():
            self.root.clipboard_clear()
            self.root.clipboard_append(link)
            messagebox.showinfo("已复制", "授权链接已复制，可发送给频道负责人。", parent=window)
        ttk.Button(window, text="复制授权链接", command=copy_link).pack(pady=12)

    def _start(self, channels, interactive):
        if self.busy:
            return
        if not CLIENT_SECRET.exists():
            messagebox.showerror("缺少 OAuth 凭据", "请先将 Google Cloud 下载的桌面 OAuth JSON 重命名为 client_secret.json，放到程序文件夹。")
            return
        self.busy = True
        for button in self.buttons:
            button.configure(state="disabled")
        threading.Thread(target=self._worker, args=(channels, interactive), daemon=True).start()

    def _worker(self, channels, interactive):
        successes = 0
        failures = 0
        try:
            source = self.output if self.output.exists() else self.source
            book = load_workbook(source)
            try:
                all_channels = channels_from_schedule(book)
                rows = ensure_channel_rows(book, all_channels)
                bindings = load_id_bindings(BINDINGS_FILE)
                for position, channel in enumerate(channels, 1):
                    self.events.put(("status", f"{position}/{len(channels)} 正在读取：{channel.name}"))
                    try:
                        cid, days = auth_and_fetch(channel, CLIENT_SECRET, TOKENS_DIR, bindings, interactive)
                        write_revenue(book, channel, days, rows)
                        refresh_totals(book, all_channels, rows)
                        save_atomic(book, self.output)
                        save_id_bindings(BINDINGS_FILE, bindings)
                        successes += 1
                        message = f"成功：{channel.name}（{cid}），API 返回并写入 {len(days)} 天；其余日期保持原样。"
                        self.events.put(("log", message))
                        self._record(channel.name, cid, "成功", len(days), "")
                    except Exception as exc:
                        failures += 1
                        message = f"跳过：{channel.name}：{exc}"
                        self.events.put(("log", message))
                        self._record(channel.name, expected_id(channel, bindings) or "", "失败", 0, str(exc))
                    finally:
                        save_id_bindings(BINDINGS_FILE, bindings)
            finally:
                book.close()
        except Exception as exc:
            failures += 1
            self.events.put(("log", f"工作簿处理失败：{exc}"))
        self.events.put(("done", f"完成：成功 {successes} 个，未更新 {failures} 个。输出：{self.output}"))

    def _record(self, name, cid, status, returned_days, error):
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        exists = LOG_FILE.exists()
        with LOG_FILE.open("a", newline="", encoding="utf-8-sig" if not exists else "utf-8") as f:
            writer = csv.writer(f)
            if not exists:
                writer.writerow(["运行时间", "频道", "频道ID", "状态", "API返回天数", "说明"])
            writer.writerow([datetime.now().isoformat(timespec="seconds"), name, cid, status, returned_days, error])

    def _drain(self):
        try:
            while True:
                kind, message = self.events.get_nowait()
                if kind == "status":
                    self.status_var.set(message)
                elif kind == "link":
                    self._show_link(message)
                elif kind == "remote_status":
                    self.remote_authorized = message
                elif kind in {"log", "done"}:
                    self.log.configure(state="normal")
                    self.log.insert("end", message + "\n")
                    self.log.see("end")
                    self.log.configure(state="disabled")
                    if kind == "done":
                        self.busy = False
                        for button in self.buttons:
                            button.configure(state="normal")
                        self.status_var.set(message)
                        self.reload()
        except queue.Empty:
            pass
        self.root.after(100, self._drain)


if __name__ == "__main__":
    window = tk.Tk()
    RevenueApp(window)
    window.mainloop()
