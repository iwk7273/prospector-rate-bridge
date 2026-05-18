"""Tk-based setup wizard for prospector-rate-bridge.

Five steps (UI is in Japanese):
    1. Welcome / overview
    2. claude.ai credentials  - paste sessionKey, fetch orgs, pick one
    3. Codex 連携 (optional)  - detect ~/.codex/auth.json, test, opt-in
    4. Scanner connection     - pick COM port, run hello-handshake test
    5. Auto-start + save      - opt in to Task Scheduler / launchd, write config
"""
from __future__ import annotations

import sys
import threading
import tkinter as tk
from tkinter import ttk, messagebox

import requests
import serial

import rb_autostart
import rb_codex
from rb_core import (
    CONFIG_PATH,
    DEFAULT_BAUD,
    fetch_organizations,
    handshake,
    list_serial_ports,
    load_config,
    save_config,
)


WINDOW_W = 560
WINDOW_H = 460


class Wizard(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Prospector Rate Bridge - セットアップ")
        self.geometry(f"{WINDOW_W}x{WINDOW_H}")
        self.minsize(WINDOW_W, WINDOW_H)

        self.state = {
            "sessionKey": "",
            "organizationId": None,
            "organizationName": None,
            "port": None,
            "baud": DEFAULT_BAUD,
            "autostart": False,
            "codexEnabled": False,
        }

        codex_detected = rb_codex.codex_available()

        existing = None
        try:
            existing = load_config()
            self.state["sessionKey"] = existing.get("sessionKey", "") or ""
            self.state["organizationId"] = existing.get("organizationId")
            self.state["organizationName"] = existing.get("organizationName")
            self.state["port"] = existing.get("port")
            self.state["baud"] = int(existing.get("baud") or DEFAULT_BAUD)
        except FileNotFoundError:
            pass
        except Exception:
            pass

        # Codex opt-in: respect prior choice if config exists; otherwise default
        # to True iff auth.json is detected (saves the user one click).
        if existing is not None and "codexEnabled" in existing:
            self.state["codexEnabled"] = bool(existing.get("codexEnabled"))
        else:
            self.state["codexEnabled"] = codex_detected

        self.state["autostart"] = (
            rb_autostart.is_registered() if rb_autostart.supported() else False
        )

        self.steps = [
            self._build_welcome,
            self._build_credentials,
            self._build_codex,
            self._build_device,
            self._build_finish,
        ]
        self.current = 0

        self._content_frame = ttk.Frame(self)
        self._content_frame.pack(fill="both", expand=True, padx=18, pady=18)

        self._nav_frame = ttk.Frame(self)
        self._nav_frame.pack(fill="x", padx=18, pady=(0, 14))
        self._cancel_btn = ttk.Button(self._nav_frame, text="キャンセル", command=self.destroy)
        self._next_btn = ttk.Button(self._nav_frame, text="次へ >", command=self._on_next)
        self._back_btn = ttk.Button(self._nav_frame, text="< 戻る", command=self._on_back)
        self._cancel_btn.pack(side="right", padx=4)
        self._next_btn.pack(side="right", padx=4)
        self._back_btn.pack(side="right", padx=4)

        self._render()

    def _render(self) -> None:
        for w in self._content_frame.winfo_children():
            w.destroy()
        self.steps[self.current]()
        self._back_btn.state(["!disabled"] if self.current > 0 else ["disabled"])
        if self.current == len(self.steps) - 1:
            self._next_btn.config(text="完了", command=self._on_finish)
        else:
            self._next_btn.config(text="次へ >", command=self._on_next)

    def _on_back(self) -> None:
        if self.current > 0:
            self.current -= 1
            self._render()

    def _on_next(self) -> None:
        if not self._validate_step():
            return
        if self.current < len(self.steps) - 1:
            self.current += 1
            self._render()

    def _on_finish(self) -> None:
        if not self._validate_step():
            return
        self._save_and_exit()

    def _validate_step(self) -> bool:
        # Step indices: 0=welcome, 1=credentials, 2=codex, 3=device, 4=finish.
        if self.current == 1:
            # sessionKey is now optional — Claude is one source of two. If the
            # user provides a sessionKey they still must pick an Organization
            # so the daemon knows which org to query.
            sk = (self.state["sessionKey"] or "").strip()
            if sk and not self.state["organizationId"]:
                messagebox.showerror(
                    "入力必須",
                    "sessionKey を入力した場合は、「Organization を取得」をクリックして "
                    "ドロップダウンから 1 つ選択してください。\n\n"
                    "Claude を使わない場合は sessionKey 欄を空にしてください。",
                )
                return False
        if self.current == 2:
            if self.state["codexEnabled"] and not rb_codex.codex_available():
                messagebox.showerror(
                    "入力必須",
                    "Codex を有効にするには ~/.codex/auth.json が必要です。\n"
                    "別ターミナルで `codex login` を実行してから再度お試しください。",
                )
                return False
        if self.current == 3:
            if not self.state["port"]:
                messagebox.showerror("入力必須", "COM ポートを選択してください。")
                return False
        if self.current == 4:
            # Final gate: at least one of Claude / Codex must be enabled.
            claude_enabled = bool((self.state["sessionKey"] or "").strip()) and bool(
                self.state["organizationId"]
            )
            codex_enabled = bool(self.state["codexEnabled"])
            if not claude_enabled and not codex_enabled:
                messagebox.showerror(
                    "入力必須",
                    "Claude または Codex のいずれかを有効にしてください。\n\n"
                    "  ・Claude: ステップ 2 で sessionKey + Organization を設定\n"
                    "  ・Codex : ステップ 3 で「Codex の使用状況も scanner に送信する」"
                    "をチェック",
                )
                return False
        return True

    def _save_and_exit(self) -> None:
        # Preserve unknown / runtime-managed keys (e.g. pollIntervalS from tray).
        try:
            existing = load_config()
        except Exception:
            existing = {}
        cfg = dict(existing)
        cfg.update({
            "sessionKey": self.state["sessionKey"],
            "organizationId": self.state["organizationId"],
            "organizationName": self.state["organizationName"],
            "port": self.state["port"],
            "baud": self.state["baud"],
            "codexEnabled": bool(self.state["codexEnabled"]),
        })
        try:
            path = save_config(cfg)
        except Exception as e:
            messagebox.showerror("保存失敗", str(e))
            return

        warn = None
        if rb_autostart.supported():
            try:
                if self.state["autostart"] and not rb_autostart.is_registered():
                    rb_autostart.register()
                elif not self.state["autostart"] and rb_autostart.is_registered():
                    rb_autostart.unregister()
            except Exception as e:
                warn = (
                    f"設定を保存しました:\n{path}\n\n"
                    f"ただし、自動起動の変更に失敗しました:\n{e}\n\n"
                    f"あとからセットアップを再実行するか、タスクを手動で登録してください。"
                )

        if warn:
            messagebox.showwarning("保存完了 (警告あり)", warn)
        else:
            messagebox.showinfo(
                "完了",
                f"設定を保存しました:\n{path}\n\n"
                "このウィンドウは閉じて構いません。daemon が既に動作中であれば、"
                "次回ポーリング時 (最長 5 分後) に新しい設定が反映されます。\n\n"
                "起動していない場合は、prospector-rate-bridge.exe または "
                "python prospector_rate_bridge.py を実行してください。",
            )
        self.destroy()

    # ---- Step builders ----

    def _build_welcome(self) -> None:
        f = self._content_frame
        ttk.Label(f, text="Prospector Rate Bridge", font=("", 16, "bold")).pack(anchor="w")
        ttk.Label(f, text="(1 / 5) ようこそ", foreground="gray").pack(anchor="w", pady=(0, 14))
        msg = (
            "このウィザードは、claude.ai および (任意で) Codex の使用状況を USB 経由で "
            "Prospector Meteorite scanner に転送するホスト側 daemon を設定します。\n\n"
            "使えるソース (少なくとも一方を有効にしてください):\n"
            "    - claude.ai の sessionKey クッキー  (Claude を表示する場合)\n"
            "    - Codex CLI の認証情報  (`codex login` で作成 / Codex を表示する場合)\n\n"
            "共通で必要なもの:\n"
            "    - USB に接続された Prospector scanner\n\n"
            "所要時間は約 1 分です。「次へ」をクリックして続行してください。"
        )
        ttk.Label(f, text=msg, wraplength=WINDOW_W - 60, justify="left").pack(anchor="w", pady=4)

    def _build_credentials(self) -> None:
        f = self._content_frame
        ttk.Label(f, text="claude.ai 認証情報", font=("", 13, "bold")).pack(anchor="w")
        ttk.Label(f, text="(2 / 5)", foreground="gray").pack(anchor="w", pady=(0, 8))
        ttk.Label(
            f,
            text=(
                "ブラウザで https://claude.ai を開き、DevTools (F12) を起動して "
                "Application → Cookies → https://claude.ai → sessionKey 行の "
                "Value 列をコピーし、下に貼り付けてください。\n\n"
                "Claude を使わない場合は sessionKey 欄を空にしたまま「次へ」"
                "をクリックしてください。"
            ),
            wraplength=WINDOW_W - 60, justify="left", foreground="gray",
        ).pack(anchor="w", pady=(0, 8))

        ttk.Label(f, text="sessionKey").pack(anchor="w")
        sk_var = tk.StringVar(value=self.state["sessionKey"])
        sk_entry = ttk.Entry(f, textvariable=sk_var, show="*", width=68)
        sk_entry.pack(anchor="w", fill="x", pady=(0, 8))

        ttk.Label(f, text="Organization (所属組織)").pack(anchor="w")
        org_var = tk.StringVar()
        org_combo = ttk.Combobox(f, textvariable=org_var, state="readonly", width=66)
        org_combo.pack(anchor="w", fill="x", pady=(0, 4))

        status_lbl = ttk.Label(f, text="", foreground="gray")
        status_lbl.pack(anchor="w", pady=(8, 0))

        orgs_holder = {"list": []}

        def on_orgs_loaded(orgs, error):
            if error:
                status_lbl.config(text=f"失敗: {error}", foreground="red")
                return
            if not orgs:
                status_lbl.config(
                    text="このアカウントから Organization が取得できませんでした。",
                    foreground="red",
                )
                return
            orgs_holder["list"] = orgs
            org_combo["values"] = [
                f"{o['name']}  ({o['uuid'][:8]}...)" for o in orgs
            ]
            preselect = 0
            for i, o in enumerate(orgs):
                if o["uuid"] == self.state["organizationId"]:
                    preselect = i
                    break
            org_combo.current(preselect)
            self.state["organizationId"] = orgs[preselect]["uuid"]
            self.state["organizationName"] = orgs[preselect]["name"]
            status_lbl.config(
                text=f"{len(orgs)} 件の Organization が見つかりました。", foreground="green"
            )

        def do_fetch():
            sk = sk_var.get().strip()
            if not sk:
                status_lbl.config(text="先に sessionKey を入力してください。", foreground="red")
                return
            status_lbl.config(text="Organization を取得中...", foreground="gray")
            self.update_idletasks()

            def worker():
                try:
                    orgs = fetch_organizations(sk)
                    self.after(0, lambda: on_orgs_loaded(orgs, None))
                except (RuntimeError, requests.RequestException) as e:
                    self.after(0, lambda exc=e: on_orgs_loaded(None, str(exc)))

            threading.Thread(target=worker, daemon=True).start()

        ttk.Button(f, text="Organization を取得", command=do_fetch).pack(
            anchor="w", pady=(8, 0)
        )

        def on_org_changed(_event=None):
            idx = org_combo.current()
            if 0 <= idx < len(orgs_holder["list"]):
                self.state["organizationId"] = orgs_holder["list"][idx]["uuid"]
                self.state["organizationName"] = orgs_holder["list"][idx]["name"]

        org_combo.bind("<<ComboboxSelected>>", on_org_changed)

        def on_sk_changed(*_):
            self.state["sessionKey"] = sk_var.get().strip()

        sk_var.trace_add("write", on_sk_changed)

        if self.state["sessionKey"] and self.state["organizationId"]:
            self.after(120, do_fetch)

    def _build_codex(self) -> None:
        f = self._content_frame
        ttk.Label(f, text="Codex 連携 (オプション)", font=("", 13, "bold")).pack(anchor="w")
        ttk.Label(f, text="(3 / 5)", foreground="gray").pack(anchor="w", pady=(0, 8))

        detected = rb_codex.codex_available()
        info_lbl = ttk.Label(f, text="", justify="left", wraplength=WINDOW_W - 60)
        info_lbl.pack(anchor="w", pady=(0, 8))

        if detected:
            try:
                auth = rb_codex.load_codex_auth()
                age = rb_codex.token_age_days(auth)
                age_str = f"{age} 日前" if age is not None else "(不明)"
                warn = ""
                if age is not None and age >= rb_codex.TOKEN_REFRESH_DAYS:
                    warn = "   ℹ 次回 fetch 時に自動更新されます"
                account_id = (auth.get("tokens") or {}).get("account_id") or "(不明)"
                info_lbl.config(
                    text=(
                        f"Codex CLI の認証情報を検出しました。\n"
                        f"    auth.json    : {rb_codex.codex_auth_path()}\n"
                        f"    account_id   : {account_id}\n"
                        f"    last_refresh : {age_str}{warn}"
                    ),
                    foreground="green",
                )
            except Exception as e:
                info_lbl.config(text=f"auth.json 読み込み失敗: {e}", foreground="red")
                detected = False
        else:
            info_lbl.config(
                text=(
                    f"Codex CLI の認証情報 ({rb_codex.codex_auth_path()}) が見つかりません。\n\n"
                    "OpenAI Codex の使用状況も scanner に表示したい場合は、別ターミナルで\n"
                    "    codex login\n"
                    "を実行してから、このウィザードを再度起動してください。\n\n"
                    "Codex を使わない場合は、このまま「次へ」で問題ありません。"
                ),
                foreground="gray",
            )

        enabled_var = tk.BooleanVar(value=bool(self.state["codexEnabled"]))

        def on_change(*_):
            self.state["codexEnabled"] = enabled_var.get()

        enabled_var.trace_add("write", on_change)

        chk = ttk.Checkbutton(
            f, text="Codex の使用状況も scanner に送信する",
            variable=enabled_var,
        )
        chk.pack(anchor="w", pady=(8, 0))
        if not detected:
            enabled_var.set(False)
            chk.state(["disabled"])

        btn_row = ttk.Frame(f)
        btn_row.pack(anchor="w", pady=(8, 0))
        status_lbl = ttk.Label(
            f, text="", foreground="gray", wraplength=WINDOW_W - 60, justify="left"
        )
        status_lbl.pack(anchor="w", pady=(8, 0))

        def on_test_done(sample, email, plan, error):
            if error:
                status_lbl.config(text=f"失敗: {error}", foreground="red")
            else:
                status_lbl.config(
                    text=(
                        f"OK: {email} (plan={plan})\n"
                        f"     5h {sample.pct5h}%  /  週次 {sample.pct_weekly}%"
                    ),
                    foreground="green",
                )

        def do_test():
            status_lbl.config(text="Codex API を呼んでいます (数秒)...", foreground="gray")
            self.update_idletasks()

            def worker():
                try:
                    auth = rb_codex.load_codex_auth()
                    data = rb_codex.fetch_codex_usage(auth)
                    summary = rb_codex.codex_account_summary(data)
                    sample = rb_codex.parse_codex_usage(data)
                    self.after(0, lambda: on_test_done(
                        sample, summary.get("email"), summary.get("plan_type"), None,
                    ))
                except (FileNotFoundError, RuntimeError, requests.RequestException) as e:
                    self.after(0, lambda exc=e: on_test_done(None, None, None, str(exc)))

            threading.Thread(target=worker, daemon=True).start()

        test_btn = ttk.Button(btn_row, text="API テスト", command=do_test)
        test_btn.pack(side="left", padx=(0, 6))
        if not detected:
            test_btn.state(["disabled"])

    def _build_device(self) -> None:
        f = self._content_frame
        ttk.Label(f, text="scanner 接続", font=("", 13, "bold")).pack(anchor="w")
        ttk.Label(f, text="(4 / 5)", foreground="gray").pack(anchor="w", pady=(0, 8))
        ttk.Label(
            f,
            text=(
                "Prospector scanner を USB に接続してください。COM ポートを選択し、"
                "「接続テスト」をクリックすると scanner から "
                "'hello meteorite-rate v1' が返ってくるはずです。"
            ),
            wraplength=WINDOW_W - 60, justify="left", foreground="gray",
        ).pack(anchor="w", pady=(0, 8))

        port_var = tk.StringVar()
        port_combo = ttk.Combobox(f, textvariable=port_var, state="readonly", width=66)
        port_combo.pack(anchor="w", fill="x", pady=(0, 4))

        ports_holder = {"list": []}

        def refresh_ports():
            ports = list_serial_ports()
            ports_holder["list"] = ports
            if not ports:
                port_combo["values"] = ["(COM ポートが見つかりません)"]
                port_combo.current(0)
                port_combo.state(["disabled"])
                self.state["port"] = None
                return
            port_combo.state(["!disabled", "readonly"])
            port_combo["values"] = [desc for (_, desc, _) in ports]

            preselect = None
            for i, (dev, _, match) in enumerate(ports):
                if self.state["port"] == dev:
                    preselect = i
                    break
            if preselect is None:
                for i, (_, _, match) in enumerate(ports):
                    if match:
                        preselect = i
                        break
            if preselect is None:
                preselect = 0
            port_combo.current(preselect)
            self.state["port"] = ports[preselect][0]

        refresh_ports()

        def on_port_changed(_event=None):
            idx = port_combo.current()
            if 0 <= idx < len(ports_holder["list"]):
                self.state["port"] = ports_holder["list"][idx][0]

        port_combo.bind("<<ComboboxSelected>>", on_port_changed)

        btn_row = ttk.Frame(f)
        btn_row.pack(anchor="w", pady=(8, 0))
        status_lbl = ttk.Label(f, text="", foreground="gray", wraplength=WINDOW_W - 60, justify="left")
        status_lbl.pack(anchor="w", pady=(8, 0))

        def on_test_done(reply, error):
            if error:
                status_lbl.config(text=f"失敗: {error}", foreground="red")
            else:
                status_lbl.config(text=f"OK: {reply}", foreground="green")

        def do_test():
            if not self.state["port"]:
                status_lbl.config(text="先に COM ポートを選択してください。", foreground="red")
                return
            status_lbl.config(
                text=f"{self.state['port']} をテスト中 (数秒かかることがあります)...",
                foreground="gray",
            )
            self.update_idletasks()

            def worker():
                try:
                    reply = handshake(self.state["port"], self.state["baud"])
                    self.after(0, lambda: on_test_done(reply, None))
                except (serial.SerialException, RuntimeError) as e:
                    self.after(0, lambda exc=e: on_test_done(None, str(exc)))

            threading.Thread(target=worker, daemon=True).start()

        def do_refresh():
            refresh_ports()
            status_lbl.config(text="ポート一覧を更新しました。", foreground="gray")

        ttk.Button(btn_row, text="接続テスト", command=do_test).pack(side="left", padx=(0, 6))
        ttk.Button(btn_row, text="ポートを再検出", command=do_refresh).pack(side="left")

    def _build_finish(self) -> None:
        f = self._content_frame
        ttk.Label(f, text="自動起動と保存", font=("", 13, "bold")).pack(anchor="w")
        ttk.Label(f, text="(5 / 5)", foreground="gray").pack(anchor="w", pady=(0, 8))

        sk = (self.state["sessionKey"] or "").strip()
        sk_display = f"{'*' * 12}{sk[-4:]}" if len(sk) > 4 else "(未設定)"
        claude_enabled = bool(sk) and bool(self.state["organizationId"])
        claude_display = "有効" if claude_enabled else "無効"
        codex_display = "有効" if self.state["codexEnabled"] else "無効"
        summary = (
            f"Claude 連携  : {claude_display}\n"
            f"  sessionKey   : {sk_display}\n"
            f"  Organization : {self.state['organizationName'] or '(未選択)'}  "
            f"({self.state['organizationId'] or '?'})\n"
            f"Codex 連携   : {codex_display}\n"
            f"COM ポート   : {self.state['port'] or '(未選択)'}\n"
            f"Baud         : {self.state['baud']}\n"
            f"設定ファイル : {CONFIG_PATH}"
        )
        ttk.Label(f, text=summary, justify="left", foreground="gray", font=("Consolas", 9)).pack(
            anchor="w", pady=(0, 14)
        )

        autostart_var = tk.BooleanVar(value=self.state["autostart"])

        def on_autostart_change(*_):
            self.state["autostart"] = autostart_var.get()

        autostart_var.trace_add("write", on_autostart_change)

        autostart_text = {
            "win32": "Windows Task Scheduler に登録 (ログオン時に自動起動)",
            "darwin": "launchd LaunchAgent に登録 (ログイン時に自動起動)",
        }.get(sys.platform, f"このプラットフォーム ({sys.platform}) では自動起動に未対応")

        chk = ttk.Checkbutton(f, text=autostart_text, variable=autostart_var)
        chk.pack(anchor="w", pady=(0, 12))
        if not rb_autostart.supported():
            chk.state(["disabled"])

        ttk.Label(
            f,
            text=(
                "「完了」をクリックすると設定を保存し、自動起動の選択も反映します。"
                "保存後は以下のいずれかで daemon を起動できます:\n"
                "    prospector-rate-bridge.exe\n"
                "    python prospector_rate_bridge.py"
            ),
            wraplength=WINDOW_W - 60, justify="left", foreground="gray",
        ).pack(anchor="w")


def run_wizard() -> None:
    Wizard().mainloop()


if __name__ == "__main__":
    run_wizard()
