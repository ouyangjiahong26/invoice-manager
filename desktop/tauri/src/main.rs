//! 桌面壳原型：拉起 Django sidecar，健康检查通过后加载本地端口。
//!
//! Rust 侧只负责进程生命周期、窗口与托盘，业务仍在 Django。应用退出
//! （窗口关闭、托盘退出）时结束 sidecar，避免残留服务进程。

#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::io::{Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use tauri::menu::{Menu, MenuItem};
use tauri::tray::TrayIconBuilder;
use tauri::{Manager, RunEvent, Url};
use tauri_plugin_shell::process::{CommandEvent, CommandChild};
use tauri_plugin_shell::ShellExt;

/// 健康检查上限：首次启动含迁移、静态文件收集与演示数据生成，给足时间。
const HEALTH_TIMEOUT: Duration = Duration::from_secs(120);

/// 持有 sidecar 子进程句柄，应用退出时统一结束。kill 按值拿所有权，
/// 存成 Option 便于取出来只结束一次。
struct SidecarHandle(Mutex<Option<CommandChild>>);

fn kill_sidecar(app: &tauri::AppHandle) {
    if let Some(state) = app.try_state::<SidecarHandle>() {
        if let Ok(mut guard) = state.0.lock() {
            if let Some(child) = guard.take() {
                let _ = child.kill();
            }
        }
    }
}

fn pick_free_port() -> std::io::Result<u16> {
    let listener = TcpListener::bind("127.0.0.1:0")?;
    Ok(listener.local_addr()?.port())
}

/// 轮询 /healthz/ 直到返回 200 或超时。用裸 TCP 发 HTTP/1.0 请求，不引 HTTP 依赖。
fn wait_healthz(addr: SocketAddr, timeout: Duration) -> bool {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if let Ok(mut stream) = TcpStream::connect_timeout(&addr, Duration::from_millis(500)) {
            let _ = stream.set_read_timeout(Some(Duration::from_millis(500)));
            let request = b"GET /healthz/ HTTP/1.0
Host: 127.0.0.1

";
            if stream.write_all(request).is_ok() {
                let mut buf = String::new();
                if stream.read_to_string(&mut buf).is_ok() {
                    // 只看状态行，响应体内容不参与判定
                    let status = buf.lines().next().unwrap_or_default();
                    if status.starts_with("HTTP/1.") && status.contains(" 200 ") {
                        return true;
                    }
                }
            }
        }
        std::thread::sleep(Duration::from_millis(300));
    }
    false
}

fn build_tray(app: &tauri::App) -> tauri::Result<()> {
    let show = MenuItem::with_id(app, "show", "显示主窗口", true, None::<&str>)?;
    let quit = MenuItem::with_id(app, "quit", "退出", true, None::<&str>)?;
    let menu = Menu::with_items(app, &[&show, &quit])?;
    TrayIconBuilder::with_id("main-tray")
        .tooltip("发票报销管理")
        .menu(&menu)
        .icon(app.default_window_icon().expect("缺少应用图标").clone())
        .on_menu_event(|app, event| match event.id.as_ref() {
            "quit" => app.exit(0),
            "show" => {
                if let Some(window) = app.get_webview_window("main") {
                    let _ = window.show();
                    let _ = window.set_focus();
                }
            }
            _ => {}
        })
        .build(app)?;
    Ok(())
}

fn main() {
    let port = match pick_free_port() {
        Ok(port) => port,
        Err(error) => {
            eprintln!("取得空闲端口失败: {error}");
            std::process::exit(1);
        }
    };
    let url: Url = format!("http://127.0.0.1:{port}/").parse().expect("解析本地地址失败");
    let addr: SocketAddr = format!("127.0.0.1:{port}").parse().expect("解析监听地址失败");

    let built = tauri::Builder::default()
        .plugin(tauri_plugin_shell::init())
        .setup(move |app| {
            let (mut rx, child) = app
                .shell()
                .sidecar("invoice-manager")?
                .args(["--port", &port.to_string(), "--no-browser"])
                .spawn()?;
            app.manage(SidecarHandle(Mutex::new(Some(child))));

            // sidecar 输出透传到宿主标准输出，便于从终端观察启动过程
            tauri::async_runtime::spawn(async move {
                while let Some(event) = rx.recv().await {
                    match event {
                        CommandEvent::Stdout(line) => {
                            println!("[sidecar] {}", String::from_utf8_lossy(&line))
                        }
                        CommandEvent::Stderr(line) => {
                            eprintln!("[sidecar] {}", String::from_utf8_lossy(&line))
                        }
                        CommandEvent::Terminated(status) => eprintln!("[sidecar] 已退出: {status:?}"),
                        _ => {}
                    }
                }
            });

            build_tray(app)?;

            if !wait_healthz(addr, HEALTH_TIMEOUT) {
                kill_sidecar(app.handle());
                return Err("sidecar 健康检查超时".into());
            }
            // 窗口打开失败同样要结束 sidecar，不让壳带着孤儿服务退出
            let opened = (|| -> Result<(), Box<dyn std::error::Error>> {
                let window = app.get_webview_window("main").ok_or("主窗口缺失")?;
                window.navigate(url)?;
                window.show()?;
                window.set_focus()?;
                Ok(())
            })();
            if let Err(error) = opened {
                kill_sidecar(app.handle());
                return Err(error);
            }
            Ok(())
        })
        .build(tauri::generate_context!());

    match built {
        Ok(app) => app.run(|app_handle, event| {
            if let RunEvent::Exit = event {
                kill_sidecar(app_handle);
            }
        }),
        Err(error) => {
            eprintln!("桌面壳启动失败: {error}");
            std::process::exit(1);
        }
    }
}
