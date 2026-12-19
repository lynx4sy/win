import json
import os
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

try:
    import numpy as np
    import sounddevice as sd
    AUDIO_AVAILABLE = True
    AUDIO_ERROR = ""
except Exception as exc:
    np = None
    sd = None
    AUDIO_AVAILABLE = False
    AUDIO_ERROR = str(exc)

CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "channels.json")
SAMPLE_RATE = 16000
BLOCK_SIZE = 512


class AudioRouter:
    """يدير التقاط الصوت من الميكروفون وبثه فعلياً إلى سماعة واحدة أو جميع السماعات المعرّفة معاً."""

    def __init__(self, on_level_callback=None):
        self.lock = threading.Lock()
        self.on_level_callback = on_level_callback
        self.input_stream = None
        self.output_streams = {}  # device_index -> OutputStream
        self.active = False
        self.master_volume = 0.85
        self.current_input_device = None

    @staticmethod
    def list_output_devices():
        if not AUDIO_AVAILABLE:
            return []
        devices = []
        try:
            for idx, dev in enumerate(sd.query_devices()):
                if dev.get("max_output_channels", 0) > 0:
                    name = dev.get("name", f"Device {idx}")
                    devices.append({"index": idx, "name": name})
        except Exception:
            pass
        return devices

    @staticmethod
    def list_input_devices():
        if not AUDIO_AVAILABLE:
            return []
        devices = []
        try:
            for idx, dev in enumerate(sd.query_devices()):
                if dev.get("max_input_channels", 0) > 0:
                    name = dev.get("name", f"Mic {idx}")
                    devices.append({"index": idx, "name": name})
        except Exception:
            pass
        return devices

    def start(self, target_device_indices, input_device_index=None, master_volume=0.85):
        self.stop()
        if not AUDIO_AVAILABLE:
            return 0, f"مكتبة الصوت غير متوفرة: {AUDIO_ERROR}"

        unique_targets = sorted(set(i for i in target_device_indices if i is not None))
        if not unique_targets:
            return 0, "لا توجد سماعات معرّفة غير مكتومة للبث."

        with self.lock:
            self.master_volume = master_volume
            self.current_input_device = input_device_index
            opened = 0
            errors = []

            for dev_idx in unique_targets:
                try:
                    stream = sd.OutputStream(
                        device=dev_idx,
                        samplerate=SAMPLE_RATE,
                        blocksize=BLOCK_SIZE,
                        channels=1,
                        dtype="float32",
                    )
                    stream.start()
                    self.output_streams[dev_idx] = stream
                    opened += 1
                except Exception as exc:
                    errors.append(f"الجهاز {dev_idx}: {exc}")

            if opened == 0:
                return 0, "تعذر فتح أي سماعة إخراج.\n" + "\n".join(errors)

            try:
                self.input_stream = sd.InputStream(
                    device=input_device_index,
                    samplerate=SAMPLE_RATE,
                    blocksize=BLOCK_SIZE,
                    channels=1,
                    dtype="float32",
                    callback=self._audio_callback,
                )
                self.input_stream.start()
                self.active = True
            except Exception as exc:
                self._stop_unlocked()
                return 0, f"تعذر فتح الميكروفون: {exc}"

            note = ""
            if errors:
                note = f"تم تشغيل {opened} سماعة مع تعذر {len(errors)} أخرى."
            return opened, note

    def _audio_callback(self, indata, frames, time_info, status):
        if not self.active or indata is None:
            return
        scaled = (indata * self.master_volume).astype("float32")
        level = float(np.clip(np.sqrt(np.mean(scaled ** 2)) * 4.0, 0.0, 1.0))

        with self.lock:
            for dev_idx, stream in list(self.output_streams.items()):
                try:
                    stream.write(scaled)
                except Exception:
                    pass

        if self.on_level_callback:
            self.on_level_callback(level)

    def set_volume(self, volume):
        with self.lock:
            self.master_volume = max(0.0, min(1.0, float(volume)))

    def _stop_unlocked(self):
        self.active = False
        if self.input_stream is not None:
            try:
                self.input_stream.stop()
                self.input_stream.close()
            except Exception:
                pass
            self.input_stream = None

        for stream in self.output_streams.values():
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
        self.output_streams.clear()

    def stop(self):
        with self.lock:
            self._stop_unlocked()
        if self.on_level_callback:
            self.on_level_callback(0.0)


class IntercomDesktopApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Intercom 10 - نسخة الكومبيوتر")
        self.root.geometry("1120x740")
        self.root.minsize(920, 620)
        self.root.configure(bg="#F3F6F9")

        self.room_active = True
        self.talk_mode = tk.StringVar(value="OPEN_MIC")  # PTT or OPEN_MIC
        self.master_volume = tk.DoubleVar(value=0.85)
        self.is_broadcast_all = False
        self.active_channel_id = None
        self.selected_input_index = None
        self.last_level = 0.0

        self.output_devices = []
        self.input_devices = []
        self.channels = self._load_channels()
        self.router = AudioRouter(on_level_callback=self._on_audio_level)

        self._build_styles()
        self._build_ui()
        self.refresh_devices(silent=True)
        self._render_channels()
        self._update_status_bar()
        self._schedule_level_refresh()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_styles(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TProgressbar", thickness=8, troughcolor="#E2E8F0", background="#00897B")

    def _default_channels(self):
        return [
            {
                "id": i + 1,
                "name": f"قناة {i + 1}",
                "device_name": "غير معرّفة",
                "device_index": None,
                "is_connected": False,
                "is_muted": False,
            }
            for i in range(10)
        ]

    def _load_channels(self):
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list) and len(data) == 10:
                    return data
            except Exception:
                pass
        return self._default_channels()

    def _save_channels(self):
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(self.channels, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _build_ui(self):
        # الشريط العلوي
        header = tk.Frame(self.root, bg="#FFFFFF", bd=0, highlightthickness=1, highlightbackground="#DCE3EA")
        header.pack(fill="x", padx=12, pady=(12, 6))

        title_frame = tk.Frame(header, bg="#FFFFFF")
        title_frame.pack(side="right", padx=14, pady=10)

        tk.Label(
            title_frame,
            text="Intercom 10 — الغرفة الرئيسية",
            font=("Segoe UI", 15, "bold"),
            fg="#0F172A",
            bg="#FFFFFF",
        ).pack(anchor="e")

        self.status_label = tk.Label(
            title_frame,
            text="0 / 10 سماعات معرّفة",
            font=("Segoe UI", 10),
            fg="#00897B",
            bg="#FFFFFF",
        )
        self.status_label.pack(anchor="e")

        actions_frame = tk.Frame(header, bg="#FFFFFF")
        actions_frame.pack(side="left", padx=14, pady=10)

        self.power_btn = tk.Button(
            actions_frame,
            text="الغرفة: تعمل",
            font=("Segoe UI", 10, "bold"),
            bg="#00897B",
            fg="#FFFFFF",
            activebackground="#00695C",
            relief="flat",
            padx=12,
            pady=6,
            cursor="hand2",
            command=self.toggle_room_power,
        )
        self.power_btn.pack(side="left", padx=4)

        tk.Button(
            actions_frame,
            text="كتم الكل",
            font=("Segoe UI", 10),
            bg="#E53935",
            fg="#FFFFFF",
            activebackground="#C62828",
            relief="flat",
            padx=12,
            pady=6,
            cursor="hand2",
            command=self.mute_all,
        ).pack(side="left", padx=4)

        tk.Button(
            actions_frame,
            text="تحديث السماعات",
            font=("Segoe UI", 10),
            bg="#1E88E5",
            fg="#FFFFFF",
            activebackground="#1565C0",
            relief="flat",
            padx=12,
            pady=6,
            cursor="hand2",
            command=self.refresh_devices,
        ).pack(side="left", padx=4)

        # شريط اختيار الميكروفون
        mic_bar = tk.Frame(self.root, bg="#F3F6F9")
        mic_bar.pack(fill="x", padx=16, pady=(2, 4))

        tk.Label(
            mic_bar,
            text="الميكروفون المستخدم للبث:",
            font=("Segoe UI", 10, "bold"),
            bg="#F3F6F9",
            fg="#334155",
        ).pack(side="right", padx=(8, 0))

        self.mic_var = tk.StringVar(value="الميكروفون الافتراضي")
        self.mic_combo = ttk.Combobox(mic_bar, textvariable=self.mic_var, state="readonly", width=48)
        self.mic_combo.pack(side="right", padx=6)
        self.mic_combo.bind("<<ComboboxSelected>>", self._on_mic_selected)

        if not AUDIO_AVAILABLE:
            tk.Label(
                mic_bar,
                text="تنبيه: ثبّت sounddevice و numpy لتفعيل البث الصوتي الحقيقي",
                font=("Segoe UI", 9, "bold"),
                bg="#FFF3CD",
                fg="#856404",
                padx=8,
                pady=3,
            ).pack(side="left", padx=4)

        # شبكة القنوات (5 × 2)
        self.grid_frame = tk.Frame(self.root, bg="#F3F6F9")
        self.grid_frame.pack(fill="both", expand=True, padx=12, pady=6)
        for c in range(5):
            self.grid_frame.columnconfigure(c, weight=1, uniform="col")
        for r in range(2):
            self.grid_frame.rowconfigure(r, weight=1, uniform="row")

        self.card_widgets = {}

        # لوحة التحكم السفلية
        bottom = tk.Frame(self.root, bg="#FFFFFF", highlightthickness=1, highlightbackground="#DCE3EA")
        bottom.pack(fill="x", padx=12, pady=(6, 12))

        top_controls = tk.Frame(bottom, bg="#FFFFFF")
        top_controls.pack(fill="x", padx=16, pady=(10, 6))

        mode_frame = tk.Frame(top_controls, bg="#FFFFFF")
        mode_frame.pack(side="right")

        tk.Radiobutton(
            mode_frame,
            text="اضغط مطولاً للتحدث (PTT)",
            variable=self.talk_mode,
            value="PTT",
            font=("Segoe UI", 10),
            bg="#FFFFFF",
            command=self._on_mode_change,
        ).pack(side="right", padx=8)

        tk.Radiobutton(
            mode_frame,
            text="وضع مفتوح",
            variable=self.talk_mode,
            value="OPEN_MIC",
            font=("Segoe UI", 10),
            bg="#FFFFFF",
            command=self._on_mode_change,
        ).pack(side="right", padx=8)

        vol_frame = tk.Frame(top_controls, bg="#FFFFFF")
        vol_frame.pack(side="left")

        self.vol_label = tk.Label(vol_frame, text="85%", font=("Segoe UI", 10, "bold"), bg="#FFFFFF", width=5)
        self.vol_label.pack(side="left")

        tk.Scale(
            vol_frame,
            from_=0,
            to=100,
            orient="horizontal",
            showvalue=False,
            length=220,
            bg="#FFFFFF",
            highlightthickness=0,
            command=self._on_volume_change,
        ).pack(side="left", padx=6)
        # ضبط القيمة الابتدائية لشريط الصوت
        vol_frame.winfo_children()[1].set(85)

        tk.Label(vol_frame, text="مستوى الصوت العام", font=("Segoe UI", 10), bg="#FFFFFF").pack(side="left", padx=4)

        btn_row = tk.Frame(bottom, bg="#FFFFFF")
        btn_row.pack(fill="x", padx=16, pady=(4, 12))

        self.broadcast_btn = tk.Button(
            btn_row,
            text="بث عبر جميع السماعات المعرّفة (0)",
            font=("Segoe UI", 12, "bold"),
            bg="#1565C0",
            fg="#FFFFFF",
            activebackground="#0D47A1",
            relief="flat",
            pady=12,
            cursor="hand2",
            command=self.toggle_broadcast_all,
        )
        self.broadcast_btn.pack(side="right", fill="x", expand=True, padx=(8, 0))

        self.ptt_btn = tk.Button(
            btn_row,
            text="اضغط للتحدث العام",
            font=("Segoe UI", 12, "bold"),
            bg="#00897B",
            fg="#FFFFFF",
            activebackground="#00695C",
            relief="flat",
            pady=12,
            cursor="hand2",
        )
        self.ptt_btn.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.ptt_btn.bind("<ButtonPress-1>", self._on_ptt_press)
        self.ptt_btn.bind("<ButtonRelease-1>", self._on_ptt_release)

    def _render_channels(self):
        for child in self.grid_frame.winfo_children():
            child.destroy()
        self.card_widgets.clear()

        for idx, ch in enumerate(self.channels):
            row = idx // 5
            col = 4 - (idx % 5)  # ترتيب من اليمين إلى اليسار (RTL)
            is_talking = self.is_broadcast_all and ch["is_connected"] and not ch["is_muted"]
            if self.active_channel_id == ch["id"] and ch["is_connected"] and not ch["is_muted"]:
                is_talking = True

            border_color = "#CBD5E1"
            if ch["is_connected"]:
                if ch["is_muted"]:
                    border_color = "#E53935"
                elif is_talking:
                    border_color = "#00A896"
                else:
                    border_color = "#1565C0"

            card = tk.Frame(
                self.grid_frame,
                bg="#FFFFFF" if ch["is_connected"] else "#EDF2F7",
                highlightthickness=2 if is_talking else 1,
                highlightbackground=border_color,
                padx=10,
                pady=10,
            )
            card.grid(row=row, column=col, sticky="nsew", padx=5, pady=5)

            top = tk.Frame(card, bg=card["bg"])
            top.pack(fill="x")

            dot = tk.Label(top, text="●", fg=border_color, bg=card["bg"], font=("Segoe UI", 11))
            dot.pack(side="right")

            tk.Label(
                top,
                text=ch["name"],
                font=("Segoe UI", 11, "bold"),
                fg="#0F172A",
                bg=card["bg"],
            ).pack(side="right", padx=(0, 6))

            tk.Button(
                top,
                text="كتم" if not ch["is_muted"] else "مكتوم",
                font=("Segoe UI", 8, "bold"),
                bg="#FFEBEE" if ch["is_muted"] else "#E2E8F0",
                fg="#C62828" if ch["is_muted"] else "#334155",
                relief="flat",
                padx=6,
                pady=2,
                cursor="hand2",
                state="normal" if ch["is_connected"] else "disabled",
                command=lambda cid=ch["id"]: self.toggle_mute(cid),
            ).pack(side="left")

            tk.Button(
                top,
                text="تعديل",
                font=("Segoe UI", 8),
                bg="#E2E8F0",
                fg="#334155",
                relief="flat",
                padx=6,
                pady=2,
                cursor="hand2",
                command=lambda cid=ch["id"]: self.open_rename_dialog(cid),
            ).pack(side="left", padx=3)

            tk.Label(
                card,
                text=ch["device_name"] if ch["is_connected"] else "غير معرّفة",
                font=("Segoe UI", 9),
                fg="#1E293B" if ch["is_connected"] else "#64748B",
                bg=card["bg"],
                anchor="e",
                wraplength=175,
                justify="right",
            ).pack(fill="x", pady=(8, 6))

            bar = ttk.Progressbar(card, mode="determinate", maximum=100, value=0)
            bar.pack(fill="x", pady=(0, 8))

            tk.Button(
                card,
                text="تغيير السماعة" if ch["is_connected"] else "تعريف سماعة BT",
                font=("Segoe UI", 9),
                bg="#E3F2FD",
                fg="#0D47A1",
                relief="flat",
                pady=5,
                cursor="hand2",
                command=lambda cid=ch["id"]: self.open_device_dialog(cid),
            ).pack(fill="x", pady=(0, 5))

            talk_btn = tk.Button(
                card,
                text="جارٍ التحدث..." if is_talking else "تحدث بالسماعة",
                font=("Segoe UI", 9, "bold"),
                bg="#D32F2F" if is_talking else "#00897B",
                fg="#FFFFFF",
                relief="flat",
                pady=6,
                cursor="hand2",
                state="normal" if (self.room_active and ch["is_connected"] and not ch["is_muted"]) else "disabled",
                command=lambda cid=ch["id"]: self.toggle_channel_talk(cid),
            )
            talk_btn.pack(fill="x")

            self.card_widgets[ch["id"]] = {"bar": bar, "talk_btn": talk_btn}

    def _update_status_bar(self):
        connected = sum(1 for c in self.channels if c["is_connected"])
        targets = sum(1 for c in self.channels if c["is_connected"] and not c["is_muted"])

        if not self.room_active:
            self.status_label.config(text="الغرفة متوقفة", fg="#D32F2F")
            self.power_btn.config(text="الغرفة: متوقفة", bg="#64748B")
        elif self.is_broadcast_all:
            self.status_label.config(text=f"بث عام نشط لـ {targets} سماعات معرّفة", fg="#D32F2F")
            self.power_btn.config(text="الغرفة: تعمل", bg="#00897B")
        elif self.active_channel_id is not None:
            ch = self._get_channel(self.active_channel_id)
            name = ch["device_name"] if ch else ""
            self.status_label.config(text=f"{connected} / 10 سماعات • البث عبر {name}", fg="#00897B")
            self.power_btn.config(text="الغرفة: تعمل", bg="#00897B")
        else:
            self.status_label.config(text=f"{connected} / 10 سماعات معرّفة", fg="#00897B")
            self.power_btn.config(text="الغرفة: تعمل", bg="#00897B")

        if self.is_broadcast_all:
            self.broadcast_btn.config(
                text=f"إيقاف البث العام ({targets} سماعات)",
                bg="#D32F2F",
                state="normal",
            )
        else:
            self.broadcast_btn.config(
                text=f"بث عبر جميع السماعات المعرّفة ({targets})",
                bg="#1565C0",
                state="normal" if (self.room_active and targets > 0) else "disabled",
            )

        if self.talk_mode.get() == "PTT":
            self.ptt_btn.config(
                text="جارٍ البث... اترك للإيقاف" if self.is_broadcast_all else "اضغط مطولاً للتحدث مع الجميع",
                bg="#D32F2F" if self.is_broadcast_all else "#00897B",
            )
        else:
            self.ptt_btn.config(
                text="الميكروفون مفتوح (اضغط للإغلاق)" if self.is_broadcast_all else "اضغط لفتح البث للجميع",
                bg="#D32F2F" if self.is_broadcast_all else "#00897B",
            )

    def _get_channel(self, channel_id):
        for ch in self.channels:
            if ch["id"] == channel_id:
                return ch
        return None

    def refresh_devices(self, silent=False):
        self.output_devices = AudioRouter.list_output_devices()
        self.input_devices = AudioRouter.list_input_devices()

        mic_labels = ["الميكروفون الافتراضي"] + [f"{d['index']}: {d['name']}" for d in self.input_devices]
        self.mic_combo["values"] = mic_labels
        if self.mic_var.get() not in mic_labels:
            self.mic_var.set("الميكروفون الافتراضي")
            self.selected_input_index = None

        if not silent:
            messagebox.showinfo(
                "تحديث السماعات",
                f"تم العثور على {len(self.output_devices)} جهاز إخراج / سماعة و{len(self.input_devices)} ميكروفون.",
            )

    def _on_mic_selected(self, _event=None):
        val = self.mic_var.get()
        if ":" in val:
            try:
                self.selected_input_index = int(val.split(":", 1)[0])
                return
            except ValueError:
                pass
        self.selected_input_index = None

    def _on_mode_change(self):
        self.stop_all_broadcast()

    def _on_volume_change(self, val):
        vol = float(val) / 100.0
        self.master_volume.set(vol)
        self.vol_label.config(text=f"{int(val)}%")
        self.router.set_volume(vol)

    def _on_ptt_press(self, _event=None):
        if not self.room_active:
            return
        if self.talk_mode.get() == "PTT":
            self.start_broadcast_all()
        else:
            self.toggle_broadcast_all()

    def _on_ptt_release(self, _event=None):
        if self.talk_mode.get() == "PTT" and self.is_broadcast_all:
            self.stop_all_broadcast()

    def toggle_room_power(self):
        self.room_active = not self.room_active
        if not self.room_active:
            self.stop_all_broadcast()
        self._render_channels()
        self._update_status_bar()

    def mute_all(self):
        for ch in self.channels:
            ch["is_muted"] = True
        self._save_channels()
        self.stop_all_broadcast()
        self._render_channels()
        self._update_status_bar()

    def toggle_mute(self, channel_id):
        ch = self._get_channel(channel_id)
        if not ch:
            return
        ch["is_muted"] = not ch["is_muted"]
        self._save_channels()

        if self.is_broadcast_all:
            self.start_broadcast_all()
        elif self.active_channel_id == channel_id and ch["is_muted"]:
            self.stop_all_broadcast()
        else:
            self._render_channels()
            self._update_status_bar()

    def start_broadcast_all(self):
        if not self.room_active:
            return
        targets = [c for c in self.channels if c["is_connected"] and not c["is_muted"]]
        if not targets:
            self.stop_all_broadcast()
            return

        indices = [c["device_index"] for c in targets if c["device_index"] is not None]
        if AUDIO_AVAILABLE and indices:
            opened, msg = self.router.start(
                target_device_indices=indices,
                input_device_index=self.selected_input_index,
                master_volume=self.master_volume.get(),
            )
            if opened == 0 and msg:
                messagebox.showwarning("تنبيه البث الصوتي", msg)
            elif msg:
                print(msg)

        self.active_channel_id = None
        self.is_broadcast_all = True
        self._render_channels()
        self._update_status_bar()

    def toggle_broadcast_all(self):
        if self.is_broadcast_all:
            self.stop_all_broadcast()
        else:
            self.start_broadcast_all()

    def toggle_channel_talk(self, channel_id):
        ch = self._get_channel(channel_id)
        if not ch or not ch["is_connected"] or ch["is_muted"] or not self.room_active:
            return

        if self.active_channel_id == channel_id and not self.is_broadcast_all:
            self.stop_all_broadcast()
            return

        if AUDIO_AVAILABLE and ch["device_index"] is not None:
            opened, msg = self.router.start(
                target_device_indices=[ch["device_index"]],
                input_device_index=self.selected_input_index,
                master_volume=self.master_volume.get(),
            )
            if opened == 0 and msg:
                messagebox.showwarning("تنبيه الصوت", msg)
                return

        self.is_broadcast_all = False
        self.active_channel_id = channel_id
        self._render_channels()
        self._update_status_bar()

    def stop_all_broadcast(self):
        self.router.stop()
        self.is_broadcast_all = False
        self.active_channel_id = None
        self.last_level = 0.0
        self._render_channels()
        self._update_status_bar()

    def open_device_dialog(self, channel_id):
        ch = self._get_channel(channel_id)
        if not ch:
            return
        self.refresh_devices(silent=True)

        win = tk.Toplevel(self.root)
        win.title(f"تعريف سماعة - {ch['name']}")
        win.geometry("460x380")
        win.transient(self.root)
        win.grab_set()
        win.configure(bg="#FFFFFF")

        tk.Label(
            win,
            text="اختر سماعة البلوتوث أو جهاز الإخراج لهذه القناة:",
            font=("Segoe UI", 11, "bold"),
            bg="#FFFFFF",
            fg="#0F172A",
        ).pack(anchor="e", padx=14, pady=(12, 8))

        listbox = tk.Listbox(win, font=("Segoe UI", 10), height=11)
        listbox.pack(fill="both", expand=True, padx=14, pady=4)

        for dev in self.output_devices:
            listbox.insert("end", f"{dev['index']}: {dev['name']}")

        if not self.output_devices:
            listbox.insert("end", "لم يتم العثور على أجهزة صوت (أو ثبّت sounddevice)")

        btn_frame = tk.Frame(win, bg="#FFFFFF")
        btn_frame.pack(fill="x", padx=14, pady=12)

        def assign_selected():
            sel = listbox.curselection()
            if not sel or not self.output_devices:
                return
            dev = self.output_devices[sel[0]]
            ch["device_index"] = dev["index"]
            ch["device_name"] = dev["name"]
            ch["is_connected"] = True
            self._save_channels()
            self._render_channels()
            self._update_status_bar()
            win.destroy()

        def unassign():
            ch["device_index"] = None
            ch["device_name"] = "غير معرّفة"
            ch["is_connected"] = False
            self._save_channels()
            if self.active_channel_id == channel_id:
                self.stop_all_broadcast()
            else:
                self._render_channels()
                self._update_status_bar()
            win.destroy()

        tk.Button(
            btn_frame,
            text="حفظ التعريف",
            font=("Segoe UI", 10, "bold"),
            bg="#00897B",
            fg="#FFFFFF",
            relief="flat",
            padx=14,
            pady=6,
            command=assign_selected,
        ).pack(side="right", padx=4)

        if ch["is_connected"]:
            tk.Button(
                btn_frame,
                text="إلغاء التعريف",
                font=("Segoe UI", 10),
                bg="#FFEBEE",
                fg="#C62828",
                relief="flat",
                padx=12,
                pady=6,
                command=unassign,
            ).pack(side="right", padx=4)

        tk.Button(
            btn_frame,
            text="إغلاق",
            font=("Segoe UI", 10),
            bg="#E2E8F0",
            relief="flat",
            padx=12,
            pady=6,
            command=win.destroy,
        ).pack(side="left", padx=4)

    def open_rename_dialog(self, channel_id):
        ch = self._get_channel(channel_id)
        if not ch:
            return

        win = tk.Toplevel(self.root)
        win.title("تغيير اسم القناة والسماعة")
        win.geometry("400x220")
        win.transient(self.root)
        win.grab_set()
        win.configure(bg="#FFFFFF")

        tk.Label(win, text="اسم القناة / الشخص:", font=("Segoe UI", 10, "bold"), bg="#FFFFFF").pack(
            anchor="e", padx=16, pady=(14, 4)
        )
        name_entry = tk.Entry(win, font=("Segoe UI", 11), justify="right")
        name_entry.insert(0, ch["name"])
        name_entry.pack(fill="x", padx=16)

        tk.Label(win, text="اسم سماعة البلوتوث:", font=("Segoe UI", 10, "bold"), bg="#FFFFFF").pack(
            anchor="e", padx=16, pady=(12, 4)
        )
        dev_entry = tk.Entry(win, font=("Segoe UI", 11), justify="right")
        dev_entry.insert(0, ch["device_name"] if ch["is_connected"] else "")
        dev_entry.pack(fill="x", padx=16)

        def save_names():
            new_name = name_entry.get().strip() or ch["name"]
            new_dev = dev_entry.get().strip() or ch["device_name"]
            ch["name"] = new_name
            ch["device_name"] = new_dev
            self._save_channels()
            self._render_channels()
            self._update_status_bar()
            win.destroy()

        btn_frame = tk.Frame(win, bg="#FFFFFF")
        btn_frame.pack(fill="x", padx=16, pady=18)

        tk.Button(
            btn_frame,
            text="حفظ",
            font=("Segoe UI", 10, "bold"),
            bg="#00897B",
            fg="#FFFFFF",
            relief="flat",
            padx=18,
            pady=6,
            command=save_names,
        ).pack(side="right", padx=4)

        tk.Button(
            btn_frame,
            text="إلغاء",
            font=("Segoe UI", 10),
            bg="#E2E8F0",
            relief="flat",
            padx=14,
            pady=6,
            command=win.destroy,
        ).pack(side="left", padx=4)

    def _on_audio_level(self, level):
        self.last_level = level

    def _schedule_level_refresh(self):
        pct = int(self.last_level * 100)
        for ch in self.channels:
            widgets = self.card_widgets.get(ch["id"])
            if not widgets:
                continue
            is_active = (
                (self.is_broadcast_all and ch["is_connected"] and not ch["is_muted"])
                or (self.active_channel_id == ch["id"] and ch["is_connected"] and not ch["is_muted"])
            )
            widgets["bar"]["value"] = pct if is_active else 0
        self.root.after(80, self._schedule_level_refresh)

    def _on_close(self):
        self.router.stop()
        self.root.destroy()


def main():
    root = tk.Tk()
    IntercomDesktopApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
