use url::{Position, Url};

#[derive(Debug, PartialEq, Eq)]
pub enum Navigation {
    Window,
    Browser,
    Deny,
}

pub fn destination(dashboard: &Url, target: &Url) -> Navigation {
    if !matches!(target.scheme(), "http" | "https")
        || target.host().is_none()
        || !target.username().is_empty()
        || target.password().is_some()
    {
        return Navigation::Deny;
    }

    if target.origin() == dashboard.origin() {
        Navigation::Window
    } else {
        Navigation::Browser
    }
}

pub fn page_suffix<'a>(dashboard: &Url, target: &'a Url) -> Option<&'a str> {
    if destination(dashboard, target) != Navigation::Window {
        return None;
    }

    let path = target.path();
    // Use the shape of the API's SPA fallback. The Dashboard handles its own route table.
    if path.starts_with("//")
        || path.starts_with("/api/")
        || path.starts_with("/mcp")
        || path.starts_with("/assets/")
        || matches!(
            path,
            "/api" | "/openapi.json" | "/docs" | "/docs/oauth2-redirect" | "/redoc"
        )
    {
        return None;
    }
    Some(&target[Position::BeforePath..])
}

pub fn restore(dashboard: Url, saved: Option<&str>) -> Url {
    let Some(saved) = saved else {
        return dashboard;
    };
    if !saved.starts_with('/') || saved.contains('\\') || saved.chars().any(char::is_control) {
        return dashboard;
    }
    match dashboard.join(saved) {
        Ok(target) if page_suffix(&dashboard, &target) == Some(saved) => target,
        _ => dashboard,
    }
}

#[cfg(test)]
mod tests {
    use super::{destination, page_suffix, restore, Navigation};
    use tauri::Url;

    fn url(text: &str) -> Url {
        Url::parse(text).unwrap()
    }

    #[test]
    fn retains_the_path_query_and_fragment_across_api_ports() {
        let old_origin = url("http://127.0.0.1:49123/tasks");
        let old_page = url("http://127.0.0.1:49123/projects/p-1?view=lanes#active");
        let saved = page_suffix(&old_origin, &old_page);
        let current = restore(url("http://127.0.0.1:49124/tasks"), saved);
        assert_eq!(
            current.as_str(),
            "http://127.0.0.1:49124/projects/p-1?view=lanes#active"
        );
    }

    #[test]
    fn falls_back_to_tasks_on_invalid_saved_pages() {
        let dashboard = url("http://127.0.0.1:49123/tasks");
        for saved in [
            None,
            Some("https://example.test/tasks"),
            Some("//example.test/tasks"),
            Some("/\\example.test/tasks"),
            Some("/api/tasks"),
            Some("/assets/index.js"),
            Some("/mcp/"),
            Some("/docs"),
            Some("/tasks\n"),
        ] {
            assert_eq!(restore(dashboard.clone(), saved), dashboard, "{saved:?}");
        }
        assert_eq!(
            restore(dashboard.clone(), Some("/assets")).path(),
            "/assets"
        );
    }

    #[test]
    fn browser_menu_can_use_the_current_page_only_on_the_dashboards_origin() {
        let dashboard = url("http://127.0.0.1:49123/tasks");
        assert_eq!(
            page_suffix(
                &dashboard,
                &url("http://127.0.0.1:49123/events?tab=all#late")
            ),
            Some("/events?tab=all#late")
        );
        assert_eq!(
            page_suffix(&dashboard, &url("http://127.0.0.1:49124/events")),
            None
        );
        assert_eq!(
            page_suffix(&dashboard, &url("http://user@127.0.0.1:49123/events")),
            None
        );
    }

    #[test]
    fn external_links_go_to_the_browser_and_other_schemes_are_denied() {
        let dashboard = url("http://127.0.0.1:49123/tasks");
        for (target, expected) in [
            ("http://127.0.0.1:49123/events", Navigation::Window),
            ("http://127.0.0.1:49124/events", Navigation::Browser),
            ("http://localhost:49123/events", Navigation::Browser),
            ("https://example.test", Navigation::Browser),
            ("https://user:pass@example.test", Navigation::Deny),
            ("file:///tmp/example", Navigation::Deny),
            ("tauri://localhost/retry", Navigation::Deny),
            ("mailto:example@example.test", Navigation::Deny),
            ("javascript:void(0)", Navigation::Deny),
        ] {
            assert_eq!(destination(&dashboard, &url(target)), expected, "{target}");
        }
    }
}
