use gpui::prelude::FluentBuilder;
use gpui::*;
use rise2_core::midi::{detect_device, flash_syx_bytes, query_identify, DeviceMode, IdentifyInfo};
use rise2_core::patch::{build_patched_syx, Preset};
use rise2_core::syx::{decode_container, sha256_hex, RiseContainer};
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::Duration;

#[derive(Default, Clone)]
struct FlashShared {
    running: bool,
    sent: usize,
    total: usize,
    acks: usize,
    last_page: Option<u8>,
    stage: String,
    result: Option<Result<usize, String>>,
}

struct RiseApp {
    device: DeviceMode,
    identify: Option<IdentifyInfo>,
    stock_path: Option<PathBuf>,
    stock: Option<RiseContainer>,
    preset: Preset,
    status: String,
    status_is_error: bool,
    flash: Arc<Mutex<FlashShared>>,
}

impl RiseApp {
    fn new(_cx: &mut Context<Self>) -> Self {
        let mut app = Self {
            device: detect_device().unwrap_or(DeviceMode::Disconnected),
            identify: None,
            stock_path: None,
            stock: None,
            preset: Preset::V1_1,
            status: "Ready. Load stock RISE+2.0.2.syx to build or flash.".into(),
            status_is_error: false,
            flash: Arc::new(Mutex::new(FlashShared::default())),
        };
        // Auto-load local stock RISE+2.0.2.syx if present in cwd
        let default_path = PathBuf::from("RISE+2.0.2.syx");
        if default_path.exists() {
            app.load_stock_file(default_path);
        }
        app
    }

    fn set_status(&mut self, msg: impl Into<String>, is_error: bool) {
        self.status = msg.into();
        self.status_is_error = is_error;
    }

    fn load_stock_file(&mut self, path: PathBuf) {
        match std::fs::read(&path) {
            Ok(raw) => match decode_container(&raw) {
                Ok(decoded) => {
                    if let Err(e) = decoded.validate_rise2_grab() {
                        self.set_status(format!("Invalid RISE 2 image: {e}"), true);
                        return;
                    }
                    if !decoded.is_stock_202() {
                        self.set_status(
                            format!(
                                "Warning: {} is not unmodified stock RISE+2.0.2.syx (sha256 {}...)",
                                path.display(),
                                &decoded.sha256[..12]
                            ),
                            true,
                        );
                        return;
                    }
                    self.stock_path = Some(path.clone());
                    self.stock = Some(decoded);
                    self.set_status(format!("Loaded stock RISE+2.0.2.syx ({})", path.display()), false);
                }
                Err(e) => self.set_status(format!("Decode failed: {e}"), true),
            },
            Err(e) => self.set_status(format!("Read failed: {e}"), true),
        }
    }

    fn refresh_device(&mut self) {
        match detect_device() {
            Ok(mode) => {
                self.device = mode;
                if !matches!(self.device, DeviceMode::AppMode { .. }) {
                    self.identify = None;
                }
                self.set_status("Refreshed MIDI ports.", false);
            }
            Err(e) => self.set_status(format!("MIDI error: {e}"), true),
        }
    }

    fn run_identify(&mut self) {
        self.refresh_device();
        match query_identify() {
            Ok(info) => {
                self.set_status(
                    format!(
                        "GRAB Identify OK — {} fw {} (sub {}, ble {}, battery {}/7)",
                        info.model, info.main_fw, info.sub_fw, info.ble_fw, info.battery
                    ),
                    false,
                );
                self.identify = Some(info);
            }
            Err(e) => {
                self.identify = None;
                self.set_status(format!("Identify failed: {e}"), true);
            }
        }
    }

    fn choose_stock_file(&mut self) {
        if let Some(path) = rfd::FileDialog::new()
            .add_filter("ROLI SysEx Firmware", &["syx"])
            .set_title("Select stock RISE+2.0.2.syx")
            .pick_file()
        {
            self.load_stock_file(path);
        }
    }

    fn export_syx(&mut self) {
        let Some(stock) = &self.stock else {
            self.set_status("Load stock RISE+2.0.2.syx first.", true);
            return;
        };
        let (bytes, patches, changed) = match build_patched_syx(stock, &self.preset.config()) {
            Ok(res) => res,
            Err(e) => {
                self.set_status(format!("Patch error: {e}"), true);
                return;
            }
        };
        let default_name = format!("rise2_cfw_{}.syx", self.preset.id().replace('.', "_"));
        if let Some(dest) = rfd::FileDialog::new()
            .add_filter("ROLI SysEx Firmware", &["syx"])
            .set_file_name(&default_name)
            .save_file()
        {
            match std::fs::write(&dest, &bytes) {
                Ok(()) => self.set_status(
                    format!(
                        "Exported {} ({} patches, {} B changed, sha256 {}...)",
                        dest.display(),
                        patches.len(),
                        changed,
                        &sha256_hex(&bytes)[..12]
                    ),
                    false,
                ),
                Err(e) => self.set_status(format!("Write failed: {e}"), true),
            }
        }
    }

    fn start_flash(&mut self, cx: &mut Context<Self>) {
        if self.flash.lock().unwrap().running {
            return;
        }
        self.refresh_device();
        if !matches!(self.device, DeviceMode::BootloaderMode { .. }) {
            self.set_status(
                "Put RISE 2 in bootloader mode first: power OFF, hold Octave (-) and (+), switch ON, then click Refresh.",
                true,
            );
            return;
        }
        let Some(stock) = &self.stock else {
            self.set_status("Load stock RISE+2.0.2.syx first.", true);
            return;
        };
        let (syx_bytes, _, _) = match build_patched_syx(stock, &self.preset.config()) {
            Ok(res) => res,
            Err(e) => {
                self.set_status(format!("Patch error: {e}"), true);
                return;
            }
        };

        {
            let mut st = self.flash.lock().unwrap();
            *st = FlashShared {
                running: true,
                sent: 0,
                total: 727,
                acks: 0,
                last_page: None,
                stage: "Starting ACK-gated USB-MIDI flash... Do NOT unplug!".into(),
                result: None,
            };
        }
        self.set_status(format!("Flashing {}... Do not touch or unplug RISE 2.", self.preset.label()), false);

        let shared = Arc::clone(&self.flash);
        std::thread::spawn(move || {
            let res = flash_syx_bytes(&syx_bytes, |prog| {
                let mut st = shared.lock().unwrap();
                st.sent = prog.sent;
                st.total = prog.total;
                st.acks = prog.acks;
                st.last_page = prog.last_page;
                st.stage = prog.stage;
            });
            let mut st = shared.lock().unwrap();
            st.running = false;
            st.result = Some(res.map_err(|e| e.to_string()));
        });

        let poll_shared = Arc::clone(&self.flash);
        cx.spawn(async move |this, cx| {
            loop {
                cx.background_executor().timer(Duration::from_millis(80)).await;
                let snap = poll_shared.lock().unwrap().clone();
                let done = !snap.running;
                let _ = this.update(cx, |app, cx| {
                    if let Some(res) = &snap.result {
                        match res {
                            Ok(acks) => {
                                app.set_status(
                                    format!("Flash complete ({acks} ACKs)! Wait 2s then click Refresh / Identify."),
                                    false,
                                );
                                app.device = detect_device().unwrap_or(DeviceMode::Disconnected);
                            }
                            Err(e) => app.set_status(format!("Flash failed: {e}"), true),
                        }
                    }
                    cx.notify();
                });
                if done {
                    break;
                }
            }
        })
        .detach();
    }
}

fn button(id: &'static str, label: &'static str, bg_hex: u32, enabled: bool) -> Stateful<Div> {
    let bg = if enabled { rgb(bg_hex) } else { rgb(0x262b36) };
    let fg = if enabled { rgb(0xffffff) } else { rgb(0x6b7280) };
    div()
        .id(id)
        .px_3()
        .py_1p5()
        .rounded_md()
        .bg(bg)
        .text_color(fg)
        .text_sm()
        .font_weight(FontWeight::SEMIBOLD)
        .when(enabled, |d| d.cursor_pointer().hover(|s| s.opacity(0.88)))
        .child(label)
}

impl Render for RiseApp {
    fn render(&mut self, _window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let flash_snap = self.flash.lock().unwrap().clone();
        let is_flashing = flash_snap.running;
        let is_bootloader = matches!(self.device, DeviceMode::BootloaderMode { .. });
        let is_app = matches!(self.device, DeviceMode::AppMode { .. });
        let has_stock = self.stock.is_some();

        let (dev_badge_color, dev_text) = match &self.device {
            DeviceMode::Disconnected => (0x6b7280, "No Seaboard RISE detected".to_string()),
            DeviceMode::AppMode { port_name } => (0x22c55e, format!("App Mode: {port_name}")),
            DeviceMode::BootloaderMode { port_name } => (0xf59e0b, format!("Bootloader Ready: {port_name}")),
        };

        let patch_preview = match self.preset {
            Preset::Stock => "0 bytes modified (stock 2.0.2)".to_string(),
            Preset::V0Smoketest => "1 patch (2 bytes modified in main, 0 in sub)".to_string(),
            Preset::V1_1 => "12 patches (22 bytes modified in main, 0 in sub)".to_string(),
        };

        let progress_frac = if flash_snap.total > 0 {
            (flash_snap.sent as f32 / flash_snap.total as f32).clamp(0.0, 1.0)
        } else {
            0.0
        };

        div()
            .flex()
            .flex_col()
            .size_full()
            .bg(rgb(0x111318))
            .text_color(rgb(0xe6e9ef))
            .p_5()
            .gap_4()
            // Header
            .child(
                div()
                    .flex()
                    .flex_col()
                    .gap_1()
                    .child(div().text_xl().font_weight(FontWeight::BOLD).child("RISE 2 Custom Firmware"))
                    .child(
                        div()
                            .text_xs()
                            .text_color(rgb(0x9aa3b2))
                            .child("Deterministic .syx patcher & ACK-gated USB-MIDI flasher • GRAB 2.x compatible"),
                    ),
            )
            // Card 1: Device
            .child(
                div()
                    .flex()
                    .flex_col()
                    .gap_2()
                    .p_3p5()
                    .rounded_lg()
                    .bg(rgb(0x1a1d24))
                    .border_1()
                    .border_color(rgb(0x2a2f3a))
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .justify_between()
                            .child(
                                div()
                                    .flex()
                                    .items_center()
                                    .gap_2()
                                    .child(div().size(px(10.0)).rounded_full().bg(rgb(dev_badge_color)))
                                    .child(div().text_sm().font_weight(FontWeight::SEMIBOLD).child(dev_text)),
                            )
                            .child(
                                div()
                                    .flex()
                                    .gap_2()
                                    .child(
                                        button("btn-refresh", "Refresh", 0x374151, !is_flashing).on_click(cx.listener(
                                            |this, _, _, cx| {
                                                this.refresh_device();
                                                cx.notify();
                                            },
                                        )),
                                    )
                                    .child(
                                        button("btn-identify", "Identify", 0x374151, is_app && !is_flashing).on_click(
                                            cx.listener(|this, _, _, cx| {
                                                this.run_identify();
                                                cx.notify();
                                            }),
                                        ),
                                    ),
                            ),
                    )
                    .when_some(self.identify.as_ref(), |card, info| {
                        card.child(div().text_xs().text_color(rgb(0x9aa3b2)).child(format!(
                            "Model {} • Main {} • Sub {} • BLE {} • Battery {}/7 • Glide {} • Press {} • Legato {}",
                            info.model,
                            info.main_fw,
                            info.sub_fw,
                            info.ble_fw,
                            info.battery,
                            info.glide,
                            info.press,
                            if info.semitone_legato { "ON" } else { "OFF" }
                        )))
                    }),
            )
            // Card 2: Stock Firmware Source
            .child(
                div()
                    .flex()
                    .items_center()
                    .justify_between()
                    .p_3p5()
                    .rounded_lg()
                    .bg(rgb(0x1a1d24))
                    .border_1()
                    .border_color(rgb(0x2a2f3a))
                    .child(
                        div()
                            .flex()
                            .flex_col()
                            .gap_0p5()
                            .child(div().text_sm().font_weight(FontWeight::SEMIBOLD).child("Stock Firmware Input"))
                            .child(div().text_xs().text_color(rgb(0x9aa3b2)).child(
                                match &self.stock_path {
                                    Some(p) => format!("Verified RISE+2.0.2.syx — {}", p.display()),
                                    None => "Select your local RISE+2.0.2.syx file".to_string(),
                                },
                            )),
                    )
                    .child(
                        button("btn-choose-syx", "Choose .syx...", 0x3b82f6, !is_flashing).on_click(cx.listener(
                            |this, _, _, cx| {
                                this.choose_stock_file();
                                cx.notify();
                            },
                        )),
                    ),
            )
            // Card 3: Preset selector
            .child(
                div()
                    .flex()
                    .flex_col()
                    .gap_2()
                    .p_3p5()
                    .rounded_lg()
                    .bg(rgb(0x1a1d24))
                    .border_1()
                    .border_color(rgb(0x2a2f3a))
                    .child(div().text_sm().font_weight(FontWeight::SEMIBOLD).child("Firmware Preset"))
                    .child(
                        div()
                            .flex()
                            .flex_col()
                            .gap_1p5()
                            .children(Preset::ALL.into_iter().map(|p| {
                                let selected = self.preset == p;
                                div()
                                    .id(SharedString::from(format!("preset-{}", p.id())))
                                    .px_3()
                                    .py_2()
                                    .rounded_md()
                                    .border_1()
                                    .border_color(if selected { rgb(0x3b82f6) } else { rgb(0x2a2f3a) })
                                    .bg(if selected { rgb(0x1e293b) } else { rgb(0x14171d) })
                                    .when(!is_flashing, |d| {
                                        d.cursor_pointer().on_click(cx.listener(move |this, _, _, cx| {
                                            this.preset = p;
                                            cx.notify();
                                        }))
                                    })
                                    .child(div().text_sm().font_weight(FontWeight::MEDIUM).child(p.label()))
                                    .child(div().text_xs().text_color(rgb(0x9aa3b2)).child(p.summary()))
                            })),
                    )
                    .child(div().text_xs().text_color(rgb(0x60a5fa)).child(patch_preview)),
            )
            // Card 4: Actions & Flash Progress
            .child(
                div()
                    .flex()
                    .flex_col()
                    .gap_2p5()
                    .p_3p5()
                    .rounded_lg()
                    .bg(rgb(0x1a1d24))
                    .border_1()
                    .border_color(rgb(0x2a2f3a))
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .justify_between()
                            .child(
                                div()
                                    .flex()
                                    .gap_2()
                                    .child(
                                        button("btn-export", "Export .syx...", 0x374151, has_stock && !is_flashing)
                                            .on_click(cx.listener(|this, _, _, cx| {
                                                this.export_syx();
                                                cx.notify();
                                            })),
                                    )
                                    .child(
                                        button(
                                            "btn-flash",
                                            if is_flashing { "Flashing..." } else { "Flash to RISE 2" },
                                            0x16a34a,
                                            has_stock && is_bootloader && !is_flashing,
                                        )
                                        .on_click(cx.listener(|this, _, _, cx| {
                                            this.start_flash(cx);
                                            cx.notify();
                                        })),
                                    ),
                            )
                            .child(
                                div()
                                    .text_xs()
                                    .text_color(rgb(0x9aa3b2))
                                    .child("Bootloader: hold Octave (-) & (+) while powering ON"),
                            ),
                    )
                    .when(is_flashing || flash_snap.sent > 0, |card| {
                        card.child(
                            div()
                                .flex()
                                .flex_col()
                                .gap_1()
                                .child(
                                    div()
                                        .h(px(8.0))
                                        .w_full()
                                        .rounded_full()
                                        .bg(rgb(0x262b36))
                                        .child(
                                            div()
                                                .h_full()
                                                .w(relative(progress_frac))
                                                .rounded_full()
                                                .bg(rgb(0x22c55e)),
                                        ),
                                )
                                .child(div().text_xs().text_color(rgb(0x9aa3b2)).child(format!(
                                    "{} (ACKs: {}{})",
                                    flash_snap.stage,
                                    flash_snap.acks,
                                    flash_snap
                                        .last_page
                                        .map(|p| format!(", page {p}/120"))
                                        .unwrap_or_default()
                                ))),
                        )
                    }),
            )
            // Status footer
            .child(
                div()
                    .text_xs()
                    .text_color(if self.status_is_error { rgb(0xf87171) } else { rgb(0x9aa3b2) })
                    .child(self.status.clone()),
            )
    }
}

fn main() {
    Application::new().run(|cx: &mut App| {
        let bounds = Bounds::centered(None, size(px(680.0), px(620.0)), cx);
        cx.open_window(
            WindowOptions {
                window_bounds: Some(WindowBounds::Windowed(bounds)),
                titlebar: Some(TitlebarOptions {
                    title: Some("RISE 2 Custom Firmware".into()),
                    ..Default::default()
                }),
                ..Default::default()
            },
            |_window, cx| cx.new(RiseApp::new),
        )
        .expect("Failed to open GPUI window");
        cx.activate(true);
    });
}
