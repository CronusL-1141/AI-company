use std::{
    env, fs,
    io::ErrorKind,
    path::{Path, PathBuf},
    sync::Mutex,
};

use tauri::{
    menu::{MenuBuilder, MenuItem, SubmenuBuilder},
    webview::{NewWindowResponse, PageLoadEvent, PermissionResponse},
    App, AppHandle, Manager, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder, Wry,
};

use crate::{
    bootstrap::{bootstrap_action, Action, Startup, StartupStep, BOOTSTRAP},
    host::{Connection, DesktopHost, StartupError},
    navigation::{destination, page_suffix, Navigation},
};

pub const LABEL: &str = "main";
const OPEN_BROWSER: &str = "open-in-browser";
const QUIT: &str = "quit";

struct Session {
    startup: Mutex<Startup>,
    page_file: Option<PathBuf>,
    browser_item: MenuItem<Wry>,
}

pub fn setup(app: &mut App) -> Result<(), Box<dyn std::error::Error>> {
    let browser_item = install_menu(app.handle())?;
    let page_file = match app.path().app_local_data_dir() {
        Ok(path) => Some(path.join("last-dashboard-page")),
        Err(error) => {
            eprintln!("读取窗口偏好路径失败：{error}");
            None
        }
    };
    app.manage(Session {
        startup: Mutex::new(Startup::Initial),
        page_file,
        browser_item,
    });

    let navigation_app = app.handle().clone();
    let popup_app = app.handle().clone();
    let window = WebviewWindowBuilder::new(app, LABEL, WebviewUrl::App("index.html".into()))
        .title("AI Team OS")
        .inner_size(1260.0, 840.0)
        .min_inner_size(720.0, 520.0)
        .visible(true)
        .devtools(false)
        .on_permission_request(|_, _| PermissionResponse::Deny)
        .on_navigation(move |url| handle_navigation(&navigation_app, url, false))
        .on_new_window(move |url, _| {
            handle_navigation(&popup_app, &url, true);
            NewWindowResponse::Deny
        })
        .on_page_load(|window, payload| {
            if payload.event() == PageLoadEvent::Finished && payload.url().as_str() == BOOTSTRAP {
                render_startup(&window);
            }
        })
        .build()?;
    start(&window, Action::Open);
    Ok(())
}

fn install_menu(app: &AppHandle) -> tauri::Result<MenuItem<Wry>> {
    let browser_item = MenuItem::with_id(app, OPEN_BROWSER, "在浏览器打开", false, None::<&str>)?;
    let quit = MenuItem::with_id(app, QUIT, "退出", true, Some("CmdOrCtrl+Q"))?;
    let file_menu = SubmenuBuilder::new(
        app,
        if cfg!(target_os = "macos") {
            "AI Team OS"
        } else {
            "文件"
        },
    )
    .item(&browser_item)
    .separator()
    .item(&quit)
    .build()?;
    let edit_menu = SubmenuBuilder::new(app, "编辑")
        .undo()
        .redo()
        .separator()
        .cut()
        .copy()
        .paste()
        .select_all()
        .build()?;
    app.set_menu(
        MenuBuilder::new(app)
            .items(&[&file_menu, &edit_menu])
            .build()?,
    )?;
    Ok(browser_item)
}

fn handle_navigation(app: &AppHandle, url: &Url, popup: bool) -> bool {
    let session = app.state::<Session>();
    let dashboard = session.dashboard();
    if url.as_str().starts_with(BOOTSTRAP) {
        return dashboard.is_none() && !popup && handle_bootstrap(app, url);
    }
    if let Some(dashboard) = dashboard {
        return match destination(&dashboard, url) {
            Navigation::Window if !popup => true,
            Navigation::Window => {
                if let Some(window) = app.get_webview_window(LABEL) {
                    if let Err(error) = window.navigate(url.clone()) {
                        eprintln!("打开窗口链接失败：{error}");
                    }
                }
                false
            }
            Navigation::Browser => {
                open_browser(url.clone());
                false
            }
            Navigation::Deny => false,
        };
    }

    false
}

fn handle_bootstrap(app: &AppHandle, url: &Url) -> bool {
    if url.as_str() == BOOTSTRAP {
        return true;
    }
    if let Some(action) = bootstrap_action(url) {
        if let Some(window) = app.get_webview_window(LABEL) {
            start(&window, action);
        }
    }
    false
}

impl Session {
    fn dashboard(&self) -> Option<Url> {
        self.startup.lock().unwrap().dashboard().cloned()
    }
}

fn start(window: &WebviewWindow, action: Action) {
    let step = window
        .state::<Session>()
        .startup
        .lock()
        .unwrap()
        .begin(action);
    let intent = match step {
        Some(StartupStep::Connect(intent)) => intent,
        Some(StartupStep::Navigate(url)) => return open_dashboard(window, url),
        None => return,
    };
    render_startup(window);

    let window = window.clone();
    tauri::async_runtime::spawn_blocking(move || {
        let reply = resolve_host(window.app_handle()).and_then(|host| host.start(intent));
        let saved = window
            .state::<Session>()
            .page_file
            .as_deref()
            .and_then(read_page);
        let window_for_ui = window.clone();
        if let Err(error) = window.run_on_main_thread(move || {
            complete_startup(&window_for_ui, reply, saved.as_deref());
        }) {
            eprintln!("处理启动结果失败：{error}");
        }
    });
}

fn resolve_host(app: &AppHandle) -> Result<DesktopHost, StartupError> {
    let resource_dir = app
        .path()
        .resource_dir()
        .map_err(|error| StartupError::Failed(format!("找不到随应用附带的资源：{error}")))?;
    let executable = env::current_exe()
        .map_err(|error| StartupError::Failed(format!("无法找到当前窗口程序：{error}")))?;
    Ok(DesktopHost::new(&resource_dir, executable))
}

fn complete_startup(
    window: &WebviewWindow,
    reply: Result<Connection, StartupError>,
    saved: Option<&str>,
) {
    let session = window.state::<Session>();
    let target = session.startup.lock().unwrap().complete(reply, saved);
    match target {
        Some(url) => open_dashboard(window, url),
        None => render_startup(window),
    }
}

fn open_dashboard(window: &WebviewWindow, url: Url) {
    let session = window.state::<Session>();
    match window.navigate(url) {
        Ok(()) => {
            if let Err(error) = session.browser_item.set_enabled(true) {
                eprintln!("无法启用浏览器菜单：{error}");
            }
        }
        Err(error) => {
            let error = StartupError::Failed(format!("无法打开 Dashboard：{error}"));
            *session.startup.lock().unwrap() = Startup::Awaiting(error);
            render_startup(window);
        }
    }
}

fn render_startup(window: &WebviewWindow) {
    if !window.url().is_ok_and(|url| url.as_str() == BOOTSTRAP) {
        return;
    }
    let session = window.state::<Session>();
    let script = session.startup.lock().unwrap().script();
    if let Some(script) = script {
        if let Err(error) = window.eval(script) {
            eprintln!("更新启动页面失败：{error}");
        }
    }
}

fn read_page(path: &Path) -> Option<String> {
    match fs::read_to_string(path) {
        Ok(value) => Some(value),
        Err(error) if error.kind() == ErrorKind::NotFound => None,
        Err(error) => {
            eprintln!("读取上次页面失败：{error}");
            None
        }
    }
}

pub fn remember_page(app: &AppHandle) {
    let Some(window) = app.get_webview_window(LABEL) else {
        return;
    };
    let session = app.state::<Session>();
    let Some(path) = session.page_file.as_deref() else {
        return;
    };
    let Some(dashboard) = session.dashboard() else {
        return;
    };
    let Ok(current) = window.url() else { return };
    let Some(page) = page_suffix(&dashboard, &current) else {
        return;
    };
    if let Err(error) = write_page(path, page) {
        eprintln!("记录上次页面失败：{error}");
    }
}

fn write_page(path: &Path, page: &str) -> std::io::Result<()> {
    fs::create_dir_all(
        path.parent()
            .expect("window preference has a parent directory"),
    )?;
    let temporary = path.with_extension("tmp");
    fs::write(&temporary, page)?;
    fs::rename(temporary, path)
}

pub fn handle_menu(app: &AppHandle, id: &str) {
    match id {
        OPEN_BROWSER => open_current_page(app),
        QUIT => app.exit(0),
        _ => {}
    }
}

fn open_current_page(app: &AppHandle) {
    let Some(window) = app.get_webview_window(LABEL) else {
        return;
    };
    let Some(dashboard) = window.state::<Session>().dashboard() else {
        return;
    };
    let Ok(current) = window.url() else { return };
    if page_suffix(&dashboard, &current).is_some() {
        open_browser(current);
    }
}

fn open_browser(url: Url) {
    tauri::async_runtime::spawn_blocking(move || {
        if let Err(error) = open::that_detached(url.as_str()) {
            eprintln!("无法打开系统浏览器：{error}");
        }
    });
}

pub fn focus_existing(app: &AppHandle) {
    let Some(window) = app.get_webview_window(LABEL) else {
        return;
    };
    if let Err(error) = window
        .unminimize()
        .and_then(|_| window.show())
        .and_then(|_| window.set_focus())
    {
        eprintln!("无法聚焦已打开的窗口：{error}");
    }
}
