#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod bootstrap;
mod host;
mod navigation;
mod window;

use tauri::{Manager, RunEvent, WindowEvent};

fn main() -> tauri::Result<()> {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| {
            window::focus_existing(app);
        }))
        .setup(window::setup)
        .on_window_event(|window, event| {
            if window.label() == window::LABEL
                && matches!(event, WindowEvent::CloseRequested { .. })
            {
                window::remember_page(window.app_handle());
            }
        })
        .on_menu_event(|app, event| window::handle_menu(app, event.id().as_ref()))
        .build(tauri::generate_context!())?;

    app.run(|app, event| match event {
        RunEvent::ExitRequested { .. } => window::remember_page(app),
        #[cfg(target_os = "macos")]
        RunEvent::Reopen { .. } => window::focus_existing(app),
        _ => {}
    });
    Ok(())
}
