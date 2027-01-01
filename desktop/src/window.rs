use crate::{
    api,
    config::{self, Result},
    network,
};
use serde_json::json;
use std::{
    path::{Path, PathBuf},
    sync::Arc,
    thread,
};
use tao::{
    dpi::{LogicalSize, PhysicalPosition, PhysicalSize},
    event::{Event, WindowEvent},
    event_loop::{ControlFlow, EventLoopBuilder},
    platform::windows::{EventLoopBuilderExtWindows, WindowExtWindows},
    window::WindowBuilder,
};
use tray_icon::{
    Icon, MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent,
    menu::{Menu, MenuEvent, MenuItem, PredefinedMenuItem},
};
use windows_sys::Win32::{
    Foundation::*,
    System::{DataExchange::*, Memory::*},
    UI::{Shell::ShellExecuteW, WindowsAndMessaging::*},
};
use wry::{WebContext, WebViewBuilder, WebViewBuilderExtWindows};
const SHOW: u32 = WM_APP + 424;
fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain([0]).collect()
}
fn title(port: u16) -> String {
    format!("Strata Launcher · {port}")
}
pub fn focus(port: u16) -> bool {
    signal(&format!("Strata Service · {port}"), SHOW)
}
pub fn focus_client(port: u16) -> bool {
    signal(&title(port), SHOW)
}
fn signal(name: &str, msg: u32) -> bool {
    unsafe {
        let h = FindWindowW(std::ptr::null(), wide(name).as_ptr());
        !h.is_null() && PostMessageW(h, msg, 0, 0) != 0
    }
}
pub fn alert(s: &str) {
    unsafe {
        MessageBoxW(
            std::ptr::null_mut(),
            wide(s).as_ptr(),
            wide("Strata Launcher").as_ptr(),
            MB_OK | MB_ICONINFORMATION,
        );
    }
}
fn clipboard(owner: isize, s: &str) -> Result<()> {
    let data = wide(s);
    unsafe {
        if OpenClipboard(owner as HWND) == 0 {
            return Err("剪贴板正忙".into());
        }
        let mem = GlobalAlloc(GMEM_MOVEABLE, data.len() * 2);
        let ptr = if mem.is_null() {
            std::ptr::null_mut()
        } else {
            GlobalLock(mem)
        };
        let mut ok = false;
        if !ptr.is_null() {
            std::ptr::copy_nonoverlapping(data.as_ptr(), ptr.cast(), data.len());
            GlobalUnlock(mem);
            ok = EmptyClipboard() != 0 && !SetClipboardData(13, mem).is_null();
        }
        if !ok && !mem.is_null() {
            GlobalFree(mem);
        }
        CloseClipboard();
        if ok {
            Ok(())
        } else {
            Err("无法写入剪贴板".into())
        }
    }
}
fn pixels(color: [u8; 3]) -> Vec<u8> {
    let mut out = Vec::new();
    for y in 0i32..32 {
        for x in 0i32..32 {
            let dx = (x - 16).abs();
            let dy = (y - 16).abs();
            let c = if (x - 26).pow(2) + (y - 26).pow(2) <= 25 {
                [color[0], color[1], color[2], 255]
            } else if dx > 9 && dy > 9 && (dx - 9).pow(2) + (dy - 9).pow(2) > 48 {
                [0; 4]
            } else if dx <= 11
                && ((2 * (y - 5) - dx).abs() <= 1
                    || (2 * (y - 5) - dx >= 0 && 2 * (y - 16) + dx <= 0)
                    || [11, 17]
                        .iter()
                        .any(|top| (2 * (y - top) - 22 + dx).abs() < 3))
            {
                [255; 4]
            } else {
                [61, 94, 232, 255]
            };
            out.extend(c);
        }
    }
    out
}
fn icon(color: [u8; 3]) -> Icon {
    Icon::from_rgba(pixels(color), 32, 32).unwrap()
}
enum Msg {
    Action(String),
    Exit,
    Error(String),
    Copy(String),
    Status(String),
}
fn save_geometry(path: &Path, w: &tao::window::Window) {
    if w.is_minimized() || w.is_maximized() {
        return;
    }
    if let Ok(pos) = w.outer_position() {
        let size = w.inner_size();
        let _ = config::write(
            path,
            &json!({"x":pos.x,"y":pos.y,"width":size.width,"height":size.height}),
        );
    }
}
fn bounds(window: &tao::window::Window) -> wry::Rect {
    let size = window.inner_size();
    wry::Rect {
        position: wry::dpi::PhysicalPosition::new(0, 0).into(),
        size: wry::dpi::PhysicalSize::new(size.width, size.height).into(),
    }
}
pub fn run(_base: PathBuf, port: u16, app: api::Launcher) {
    let app = Arc::new(app);
    let events = event_loop();
    let proxy = events.create_proxy();
    let notifier = proxy.clone();
    let _ = app.notify.set(Arc::new(move |status| {
        let _ = notifier.send_event(Msg::Status(status));
    }));
    let window = WindowBuilder::new()
        .with_visible(false)
        .with_title(format!("Strata Service · {port}"))
        .build(&events)
        .unwrap();
    let status = MenuItem::new("引擎未运行", false, None);
    let menu = Menu::new();
    menu.append(&status).unwrap();
    for (id, label) in [
        ("open", "打开启动器"),
        ("web", "在浏览器中打开"),
        ("", ""),
        ("start", "启动引擎"),
        ("stop", "停止引擎"),
        ("", ""),
        ("lan", "复制局域网地址"),
        ("tail", "复制 Tailscale 地址"),
        ("", ""),
        ("quit", "退出后台服务"),
    ] {
        if id.is_empty() {
            menu.append(&PredefinedMenuItem::separator()).unwrap()
        } else {
            menu.append(&MenuItem::with_id(id, label, true, None))
                .unwrap()
        }
    }
    let tray = TrayIconBuilder::new()
        .with_icon(icon([166, 173, 186]))
        .with_tooltip("Strata Launcher")
        .with_menu(Box::new(menu))
        .with_menu_on_left_click(false)
        .build()
        .unwrap();
    let p = proxy.clone();
    MenuEvent::set_event_handler(Some(move |e: MenuEvent| {
        let _ = p.send_event(Msg::Action(e.id.0));
    }));
    let p = proxy.clone();
    TrayIconEvent::set_event_handler(Some(move |e: TrayIconEvent| {
        if matches!(
            e,
            TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            }
        ) {
            let _ = p.send_event(Msg::Action("open".into()));
        }
    }));
    let p = proxy.clone();
    let service = app.clone();
    thread::spawn(move || {
        api::serve_shared(service);
        let _ = p.send_event(Msg::Exit);
    });
    if !std::env::args().any(|a| a == "--background") {
        let _ = proxy.send_event(Msg::Action("open".into()));
    }
    let origin = format!("http://127.0.0.1:{port}/");
    let mut child = None::<std::process::Child>;
    let mut last = String::new();
    events.run(move |ev, _, flow| {
        *flow = ControlFlow::Wait;
        match ev {
            Event::UserEvent(Msg::Exit) => {
                signal(&title(port), WM_CLOSE);
                *flow = ControlFlow::Exit
            }
            Event::UserEvent(Msg::Error(e)) => alert(&e),
            Event::UserEvent(Msg::Copy(s)) => {
                if let Err(e) = clipboard(window.hwnd(), &s) {
                    alert(&e)
                }
            }
            Event::UserEvent(Msg::Status(s)) => {
                if last != s {
                    let (label, color) = match s.as_str() {
                        "ready" => ("引擎运行中", [27, 193, 115]),
                        "loading" => ("引擎启动中", [255, 152, 30]),
                        "error" => ("引擎异常", [230, 61, 61]),
                        _ => ("引擎未运行", [166, 173, 186]),
                    };
                    status.set_text(label);
                    let _ = tray.set_icon(Some(icon(color)));
                    last = s;
                }
            }
            Event::UserEvent(Msg::Action(a)) => match a.as_str() {
                "open" => {
                    if !focus_client(port)
                        && !child
                            .as_mut()
                            .is_some_and(|p| matches!(p.try_wait(), Ok(None)))
                    {
                        let mut cmd = std::process::Command::new(std::env::current_exe().unwrap());
                        cmd.args(["--client", "--port", &port.to_string()]);
                        if std::env::args().any(|s| s == "--gpu") {
                            cmd.arg("--gpu");
                        }
                        match cmd.spawn() {
                            Ok(p) => child = Some(p),
                            Err(e) => alert(&e.to_string()),
                        }
                    }
                }
                "web" => unsafe {
                    ShellExecuteW(
                        window.hwnd() as HWND,
                        wide("open").as_ptr(),
                        wide(&origin).as_ptr(),
                        std::ptr::null(),
                        std::ptr::null(),
                        SW_SHOWNORMAL,
                    );
                },
                "quit" => {
                    if !app.shutdown() {
                        alert("引擎仍在运行。请先停止引擎，或只关闭窗口。")
                    }
                }
                _ => {
                    let app = app.clone();
                    let p = proxy.clone();
                    thread::spawn(move || {
                        let result = match a.as_str() {
                            "tail" => network::serve(&json!({"port":port})).and_then(|(_, v)| {
                                v["urls"][0]
                                    .as_str()
                                    .map(|s| Msg::Copy(s.into()))
                                    .ok_or_else(|| "Tailscale 访问尚未开启".into())
                            }),
                            "lan" => app.lan_url(port).map(Msg::Copy),
                            "start" | "stop" => app.tray_engine(a == "start").map(Msg::Status),
                            _ => return,
                        };
                        let _ = p.send_event(result.unwrap_or_else(Msg::Error));
                    });
                }
            },
            _ => {}
        }
    });
}
fn event_loop() -> tao::event_loop::EventLoop<Msg> {
    let mut builder = EventLoopBuilder::<Msg>::with_user_event();
    let signal = Arc::new(std::sync::OnceLock::<tao::event_loop::EventLoopProxy<Msg>>::new());
    let show = signal.clone();
    builder.with_msg_hook(move |ptr| {
        if unsafe { (*ptr.cast::<MSG>()).message } == SHOW {
            if let Some(p) = show.get() {
                let _ = p.send_event(Msg::Action("open".into()));
            }
            return true;
        }
        false
    });
    let events = builder.build();
    let proxy = events.create_proxy();
    let _ = signal.set(proxy.clone());
    events
}

pub fn client(base: PathBuf, port: u16) {
    let events = event_loop();
    let geometry = base.join("config/window.json");
    let g = config::read(&geometry, json!({})).unwrap_or_default();
    let mut wb = WindowBuilder::new()
        .with_visible(false)
        .with_title(title(port))
        .with_inner_size(LogicalSize::new(1100., 760.))
        .with_window_icon(tao::window::Icon::from_rgba(pixels([72, 102, 232]), 32, 32).ok());
    if let (Some(x), Some(y), Some(w), Some(h)) = (
        g["x"].as_i64(),
        g["y"].as_i64(),
        g["width"].as_u64(),
        g["height"].as_u64(),
    ) {
        if events.available_monitors().any(|m| {
            let p = m.position();
            let s = m.size();
            x + 100 > p.x as i64
                && y + 24 > p.y as i64
                && x + 100 < p.x as i64 + s.width as i64
                && y + 24 < p.y as i64 + s.height as i64
        }) {
            wb = wb
                .with_position(PhysicalPosition::new(x as i32, y as i32))
                .with_inner_size(PhysicalSize::new(
                    w.clamp(320, 16000) as u32,
                    h.clamp(240, 16000) as u32,
                ));
        }
    }
    let window = wb.build(&events).unwrap();
    let origin = format!("http://127.0.0.1:{port}/");
    let gpu = std::env::args().any(|a| a == "--gpu");
    let mut view = None::<wry::WebView>;
    let _ = events.create_proxy().send_event(Msg::Action("open".into()));
    events.run(move |ev, _, flow| {
        *flow = ControlFlow::Wait;
        match ev {
            Event::WindowEvent {
                event: WindowEvent::CloseRequested,
                ..
            } => {
                save_geometry(&geometry, &window);
                *flow = ControlFlow::Exit;
            }
            Event::WindowEvent {
                event: WindowEvent::Resized(_),
                ..
            } => {
                if let Some(w) = &view {
                    let minimized = window.is_minimized();
                    if !minimized {
                        let _ = w.set_bounds(bounds(&window));
                    }
                    let _ = w.set_visible(!minimized);
                }
            }
            Event::UserEvent(Msg::Action(_)) => {
                if view.is_none() {
                    let url = origin.clone();
                    let mut ctx = WebContext::new(Some(base.join("WebView2")));
                    let result = WebViewBuilder::new_with_web_context(&mut ctx)
                        .with_additional_browser_args(if gpu { "" } else { "--disable-gpu" })
                        .with_url(&origin)
                        .with_devtools(false)
                        .with_navigation_handler(move |u| u.starts_with(&url))
                        .with_new_window_req_handler(|_, _| wry::NewWindowResponse::Deny)
                        // Child mode owns and destroys the native container on drop.
                        .with_bounds(bounds(&window))
                        .build_as_child(&window);
                    match result {
                        Ok(v) => view = Some(v),
                        Err(e) => {
                            alert(&e.to_string());
                            return;
                        }
                    }
                }
                window.set_visible(true);
                window.set_minimized(false);
                window.set_focus();
                if let Some(w) = &view {
                    let _ = w.focus();
                }
            }
            _ => {}
        }
    });
}
