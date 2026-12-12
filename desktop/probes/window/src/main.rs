use std::error::Error;
use std::net::Ipv4Addr;
use std::path::PathBuf;
use tauri::webview::{NewWindowResponse, PageLoadEvent};
use tauri::{Manager, Url, WebviewUrl, WebviewWindowBuilder};

fn fixture_url(value: &str) -> Result<Url, Box<dyn Error>> {
    let url = Url::parse(value)?;
    let is_loopback = url
        .host_str()
        .and_then(|host| host.parse::<Ipv4Addr>().ok())
        .is_some_and(|address| address.is_loopback());
    if url.scheme() != "http"
        || !is_loopback
        || url.port().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.path() != "/"
        || url.query().is_some()
        || url.fragment().is_some()
    {
        return Err("expected an IPv4 loopback HTTP fixture with an explicit port".into());
    }
    Ok(url)
}

fn main() -> Result<(), Box<dyn Error>> {
    let mut arguments = std::env::args_os().skip(1);
    let origin = arguments.next().ok_or("missing fixture origin")?;
    let url = fixture_url(origin.to_str().ok_or("fixture origin must be UTF-8")?)?;
    let data_directory = PathBuf::from(arguments.next().ok_or("missing temporary data directory")?);
    if arguments.next().is_some() {
        return Err("unexpected arguments".into());
    }

    tauri::Builder::default()
        .setup(move |app| {
            #[cfg(target_os = "macos")]
            app.set_activation_policy(tauri::ActivationPolicy::Accessory);

            let allowed = url.origin();
            let completion_origin = allowed.clone();
            let window = WebviewWindowBuilder::new(app, "probe", WebviewUrl::External(url))
                .visible(false)
                .focused(false)
                .incognito(true)
                .data_directory(data_directory)
                .on_navigation(move |target| {
                    if target.origin() == allowed {
                        return true;
                    }
                    println!("navigation-denied {target}");
                    false
                })
                .on_new_window(|target, _| {
                    println!("popup-denied {target}");
                    NewWindowResponse::Deny
                })
                .on_page_load(move |window, payload| {
                    if payload.event() == PageLoadEvent::Finished
                        && payload.url().origin() == completion_origin
                        && payload.url().path() == "/complete"
                    {
                        match window.close() {
                            Ok(()) => println!("window-close-requested"),
                            Err(error) => {
                                eprintln!("window close failed: {error}");
                                window.app_handle().exit(1);
                            }
                        }
                    }
                })
                .build()?;
            if window.is_visible()? {
                return Err("probe window was visible".into());
            }
            println!("window-hidden");
            Ok(())
        })
        .run(tauri::generate_context!())?;
    Ok(())
}
