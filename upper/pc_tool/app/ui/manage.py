"""面部数据管理：住户列表 + 识别历史（每行后半段是采集时间/快照）。

识别历史读的是 events 表：登记住户会写一条 kind=system 的记录，
认出住户/陌生人也各写一条，所以这里能看到"什么时候、谁、相似度多少、采集照在哪"。
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk

from .base import Page
from app.ui.enroll import normalize_gender

KIND_TEXT = {
    "owner": "认出住户",
    "stranger": "陌生人",
    "unrecognized": "未识别",
    "system": "系统/登记",
    "weapon": "武器告警",
    "weapon_review": "武器待复查",
}


class ManagePage(Page):
    title = "面部管理"

    def __init__(self, master, app) -> None:
        super().__init__(master, app)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        bar = ttk.Frame(self)
        bar.grid(row=0, column=0, sticky="ew")
        ttk.Button(bar, text="刷新", command=self.reload).grid(row=0, column=0, padx=4)
        ttk.Button(bar, text="改资料", command=self.edit_selected).grid(row=0, column=1, padx=4)
        ttk.Button(bar, text="删除", command=self.delete_selected).grid(row=0, column=2, padx=4)
        ttk.Button(bar, text="查看采集照", command=self.open_photo).grid(row=0, column=3, padx=4)
        self.count_label = ttk.Label(bar, text="")
        self.count_label.grid(row=0, column=4, padx=12)

        panes = ttk.PanedWindow(self, orient="vertical")
        panes.grid(row=1, column=0, sticky="nsew", pady=(8, 0))

        # ---------- 住户列表 ----------
        owners_frame = ttk.LabelFrame(panes, text="已登记住户", padding=6)
        owners_frame.rowconfigure(0, weight=1)
        owners_frame.columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(
            owners_frame, columns=("id", "name", "gender", "phone", "created", "descriptor"), show="headings"
        )
        for column, text, width in (
            ("id", "编号", 140),
            ("name", "姓名", 120),
            ("gender", "性别", 60),
            ("phone", "电话", 120),
            ("created", "登记时间", 160),
            ("descriptor", "特征版本", 120),
        ):
            self.tree.heading(column, text=text)
            self.tree.column(column, width=width, anchor="w")
        self.tree.grid(row=0, column=0, sticky="nsew")
        owner_scroll = ttk.Scrollbar(owners_frame, orient="vertical", command=self.tree.yview)
        owner_scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=owner_scroll.set)
        self.tree.bind("<Double-1>", lambda _event: self.show_detail())
        panes.add(owners_frame, weight=2)

        # ---------- 识别历史 ----------
        history_frame = ttk.LabelFrame(panes, text="识别历史（后半段是采集时间与采集照）", padding=6)
        history_frame.rowconfigure(0, weight=1)
        history_frame.columnconfigure(0, weight=1)
        self.history = ttk.Treeview(
            history_frame,
            columns=("kind", "object", "score", "event_time", "snap"),
            show="headings",
            height=10,
        )
        # 注意顺序：时间/快照放在后半段，一行扫过去先看"谁、多像"，再看"什么时候采的"
        for column, text, width in (
            ("kind", "类型", 90),
            ("object", "对象", 130),
            ("score", "相似度", 70),
            ("event_time", "采集时间", 170),
            ("snap", "采集照", 320),
        ):
            self.history.heading(column, text=text)
            self.history.column(column, width=width, anchor="w")
        self.history.grid(row=0, column=0, sticky="nsew")
        history_scroll = ttk.Scrollbar(history_frame, orient="vertical", command=self.history.yview)
        history_scroll.grid(row=0, column=1, sticky="ns")
        self.history.configure(yscrollcommand=history_scroll.set)
        self.history.bind("<Double-1>", lambda _event: self.open_history_snap())
        panes.add(history_frame, weight=3)

        # ---------- 陌生人（按人聚合） ----------
        # 改造前这里只有 events 里散落的 kind='unrecognized'，看不出"同一个人来过几次"。
        strangers_frame = ttk.LabelFrame(panes, text="陌生人档案（按人聚合，同一人只占一行）", padding=6)
        strangers_frame.rowconfigure(0, weight=1)
        strangers_frame.columnconfigure(0, weight=1)
        self.strangers = ttk.Treeview(
            strangers_frame,
            columns=("sid", "hits", "events", "first", "last", "desc", "snap"),
            show="headings",
            height=6,
        )
        for column, text, width in (
            ("sid", "陌生人编号", 150),
            ("hits", "出现次数", 70),
            ("events", "关联事件", 70),
            ("first", "首次", 150),
            ("last", "最近", 150),
            ("desc", "备注", 120),
            ("snap", "最近采集照", 260),
        ):
            self.strangers.heading(column, text=text)
            self.strangers.column(column, width=width, anchor="w")
        self.strangers.grid(row=0, column=0, sticky="nsew")
        stranger_scroll = ttk.Scrollbar(strangers_frame, orient="vertical", command=self.strangers.yview)
        stranger_scroll.grid(row=0, column=1, sticky="ns")
        self.strangers.configure(yscrollcommand=stranger_scroll.set)
        self.strangers.bind("<Double-1>", lambda _event: self.open_stranger_snap())
        panes.add(strangers_frame, weight=2)

        self._snap_paths = {}
        self._stranger_snaps = {}

    # ---------- 生命周期 ----------
    def on_show(self) -> None:
        self.reload()

    def reload(self) -> None:
        rows = self.app.data.owner_records()
        for item in self.tree.get_children():
            self.tree.delete(item)
        for row in rows:
            self.tree.insert(
                "",
                "end",
                iid=row["owner_id"],
                values=(
                    row["owner_id"],
                    row["name"],
                    normalize_gender(row.get("gender")),
                    row["phone"] or "",
                    row["created_at"],
                    row.get("dense_descriptor") or row.get("descriptor") or "-",
                ),
            )
        self.count_label.configure(text="共 %d 位住户" % len(rows))

        events = self.app.data.events(200)
        for item in self.history.get_children():
            self.history.delete(item)
        self._snap_paths.clear()
        for event in events:
            snap = event["snap_path"] or ""
            label = KIND_TEXT.get(event["kind"], event["kind"])
            who = event["name"] or event["owner_id"] or event["stranger_id"] or "-"
            item = self.history.insert(
                "",
                "end",
                values=(label, who, "%.2f" % float(event["score"]), event["event_time"], snap or "（无采集照）"),
            )
            if snap:
                self._snap_paths[item] = snap

        # 陌生人：按人聚合（同一个人来了 N 次也只占一行）
        for item in self.strangers.get_children():
            self.strangers.delete(item)
        self._stranger_snaps.clear()
        summaries = self.app.data.stranger_summaries(200)
        for row in summaries:
            keys = row.keys()
            sid = row["stranger_id"]
            snap = (row["face_path"] if "face_path" in keys else "") or ""
            item = self.strangers.insert(
                "",
                "end",
                values=(
                    sid,
                    int(row["hits"] or 0) if row["hits"] is not None else 0,
                    int(row["events"] or 0),
                    (row["first_event"] if "first_event" in keys else "") or row["created_at"] or "-",
                    (row["last_event"] if "last_event" in keys else "") or row["last_seen"] or "-",
                    (row["description"] if "description" in keys else "") or "-",
                    snap or "（无采集照）",
                ),
            )
            if snap:
                self._stranger_snaps[item] = snap
        self.count_label.configure(
            text="共 %d 位住户｜%d 位陌生人档案｜最近 %d 条事件" % (len(rows), len(summaries), len(events))
        )

    # ---------- 操作 ----------
    def selected(self):
        selection = self.tree.selection()
        return selection[0] if selection else None

    def show_detail(self) -> None:
        owner_id = self.selected()
        if owner_id is None:
            return
        values = self.tree.item(owner_id, "values")
        messagebox.showinfo(
            "住户详情",
            "编号：%s\n姓名：%s\n性别：%s\n电话：%s\n登记时间：%s\n特征版本：%s" % values,
        )

    def open_photo(self) -> None:
        """打开选中住户最近的采集照（登记照在 data/snaps/ 下）。"""
        owner_id = self.selected()
        if owner_id is None:
            messagebox.showinfo("面部管理", "请先选中一行")
            return
        for event in self.app.data.events(200):
            if event["owner_id"] == owner_id and event["snap_path"]:
                self._open_file(event["snap_path"])
                return
        messagebox.showinfo("面部管理", "这位住户还没有采集照（旧版登记没有存照，请重新采集）")

    def open_history_snap(self) -> None:
        selection = self.history.selection()
        if not selection:
            return
        path = self._snap_paths.get(selection[0])
        if not path:
            messagebox.showinfo("面部管理", "这条记录没有采集照")
            return
        self._open_file(path)

    def open_stranger_snap(self) -> None:
        selection = self.strangers.selection()
        if not selection:
            return
        path = self._stranger_snaps.get(selection[0])
        if not path:
            messagebox.showinfo("面部管理", "这位陌生人还没有采集照")
            return
        self._open_file(path)

    def _open_file(self, relative: str) -> None:
        path = self.app.config.output_dir() / relative
        if not path.exists():
            messagebox.showerror("面部管理", "文件不存在：%s" % path)
            return
        try:
            subprocess.Popen(["xdg-open", str(path)])
        except Exception:
            messagebox.showinfo("采集照", "路径：%s" % path)

    def edit_selected(self) -> None:
        owner_id = self.selected()
        if owner_id is None:
            messagebox.showinfo("面部管理", "请先选中一行")
            return
        values = self.tree.item(owner_id, "values")
        name = simpledialog.askstring("改资料", "姓名", initialvalue=values[1], parent=self)
        if name is None:
            return
        phone = simpledialog.askstring("改资料", "电话", initialvalue=values[3], parent=self) or ""
        if self.app.data.update_profile(owner_id, name, values[2], phone):
            self.app.log("已更新住户资料 %s" % owner_id)
            self.after(600, self.reload)

    def delete_selected(self) -> None:
        owner_id = self.selected()
        if owner_id is None:
            messagebox.showinfo("面部管理", "请先选中一行")
            return
        if not messagebox.askyesno("删除确认", "确定删除住户 %s 及其人脸特征？" % owner_id):
            return
        if self.app.data.delete_owner(owner_id):
            self.app.log("已删除住户 %s" % owner_id)
            # 数据库读在后台线程，缓存最多 3s 后更新，稍等再刷新列表
            self.after(600, self.reload)
        else:
            messagebox.showerror("删除失败", "数据库删除失败，详见日志")
