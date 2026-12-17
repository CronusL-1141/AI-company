use url::Url;

use crate::{
    host::{Connection, Intent, StartupError},
    navigation::restore,
};

#[cfg(windows)]
pub const BOOTSTRAP: &str = "http://tauri.localhost/";
#[cfg(not(windows))]
pub const BOOTSTRAP: &str = "tauri://localhost/";

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Action {
    Open,
    ChooseData(usize),
    Resume,
    Continue,
}

#[derive(Debug, Eq, PartialEq)]
pub enum StartupStep {
    Connect(Intent),
    Navigate(Url),
}

pub enum Startup {
    Initial,
    Connecting,
    Awaiting(StartupError),
    AwaitingContinue { notice: String, target: Url },
    Ready(Url),
}

pub fn bootstrap_action(url: &Url) -> Option<Action> {
    match url.as_str().strip_prefix(BOOTSTRAP)? {
        "retry" => Some(Action::Open),
        "choose-data/0" => Some(Action::ChooseData(0)),
        "choose-data/1" => Some(Action::ChooseData(1)),
        "resume" => Some(Action::Resume),
        "continue" => Some(Action::Continue),
        _ => None,
    }
}

impl Startup {
    pub fn dashboard(&self) -> Option<&Url> {
        match self {
            Startup::Ready(url) => Some(url),
            _ => None,
        }
    }

    pub fn complete(
        &mut self,
        reply: Result<Connection, StartupError>,
        saved: Option<&str>,
    ) -> Option<Url> {
        *self = match reply {
            Ok(connection) => {
                let target = restore(connection.tasks_url, saved);
                match connection.notice {
                    Some(notice) => Startup::AwaitingContinue { notice, target },
                    None => Startup::Ready(target),
                }
            }
            Err(error) => Startup::Awaiting(error),
        };
        self.dashboard().cloned()
    }

    pub fn begin(&mut self, action: Action) -> Option<StartupStep> {
        let intent = match (&*self, action) {
            (Startup::AwaitingContinue { target, .. }, Action::Continue) => {
                let target = target.clone();
                *self = Startup::Ready(target.clone());
                return Some(StartupStep::Navigate(target));
            }
            (Startup::Initial | Startup::Awaiting(StartupError::Failed(_)), Action::Open) => {
                Intent::Open { data_dir: None }
            }
            (Startup::Awaiting(StartupError::Paused(_)), Action::Resume) => Intent::Resume,
            (
                Startup::Awaiting(StartupError::DataChoice(_, choices)),
                Action::ChooseData(index),
            ) => Intent::Open {
                data_dir: Some(choices.get(index)?.data_dir.clone()),
            },
            _ => return None,
        };
        *self = Startup::Connecting;
        Some(StartupStep::Connect(intent))
    }

    pub fn script(&self) -> Option<String> {
        let (message, english_message, action, choices) = match self {
            Startup::Awaiting(StartupError::Failed(message)) => {
                (message.as_str(), None, Some("retry"), None)
            }
            Startup::Awaiting(StartupError::Paused(message)) => {
                (message.as_str(), None, Some("resume"), None)
            }
            Startup::Awaiting(StartupError::DataChoice(message, candidates)) => {
                let details: Vec<_> = candidates
                    .iter()
                    .map(|candidate| {
                        (
                            &candidate.database,
                            candidate.size_bytes,
                            &candidate.modified_at,
                        )
                    })
                    .collect();
                (
                    message.as_str(),
                    Some("Found two databases. Choose one to open. Both will be kept."),
                    None,
                    Some(serde_json::json!(details)),
                )
            }
            Startup::AwaitingContinue { notice, .. } => {
                (notice.as_str(), None, Some("continue"), None)
            }
            Startup::Initial | Startup::Connecting => (
                "正在准备 AI Team OS…第一次打开可能需要一两分钟。",
                Some("Preparing AI Team OS… The first launch may take a minute or two."),
                None,
                None,
            ),
            Startup::Ready(_) => return None,
        };
        let message = serde_json::json!(message);
        let english_message = serde_json::json!(english_message);
        let action = serde_json::json!(action);
        let choices = choices.unwrap_or(serde_json::Value::Null);
        Some(format!(
            r#"((visibleAction, choices) => {{
            const english = /^en(?:-|$)/i.test(navigator.language);
            const status = document.getElementById('startup-status');
            const translation = english ? {english_message} : null;
            status.textContent = translation ?? {message};
            status.lang = translation === null ? document.documentElement.lang : 'en';
            for (const action of ['retry', 'resume', 'continue']) {{
                document.getElementById('startup-' + action).hidden = action !== visibleAction;
            }}
            const dataChoice = document.getElementById('startup-data-choice');
            dataChoice.hidden = !choices;
            if (english && choices) {{
                dataChoice.lang = 'en';
                dataChoice.setAttribute('aria-label', 'Existing databases');
                for (const link of dataChoice.querySelectorAll('a')) {{
                    link.textContent = 'Use this database';
                }}
            }}
            const modified = english ? ' bytes · Modified ' : ' 字节 · 修改于 ';
            choices?.forEach(([path, bytes, mtime], index) => {{
                document.getElementById('candidate-path-' + index).textContent = path;
                document.getElementById('candidate-details-' + index).textContent =
                    bytes + modified + mtime;
            }});
        }})({action}, {choices});"#
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::{
        bootstrap_action, Action, Connection, Intent, Startup, StartupError, StartupStep, Url,
        BOOTSTRAP,
    };

    const WAITING_STATUS: &str = "正在准备 AI Team OS…第一次打开可能需要一两分钟。";
    const ENGLISH_WAITING_STATUS: &str =
        "Preparing AI Team OS… The first launch may take a minute or two.";

    #[test]
    fn startup_waiting_page_shows_the_estimate_without_install_controls() {
        // Given the window has just opened, show the wait estimate without an installation choice.
        let page = include_str!("../bootstrap/index.html");
        assert!(page.contains(&format!(r#"role="status">{WAITING_STATUS}</p>"#)));
        for obsolete in [
            "startup-login-note",
            "startup-install",
            "href=\"install",
            "on-demand",
        ] {
            assert!(!page.contains(obsolete), "{obsolete}");
        }
    }

    #[test]
    fn startup_waiting_status_keeps_the_first_open_delay_while_connecting() {
        // The localized wait estimate remains available while the window is connecting.
        let mut startup = Startup::Initial;
        let assert_waiting_status = |startup: &Startup| {
            let script = startup.script().unwrap();
            for text in [WAITING_STATUS, ENGLISH_WAITING_STATUS] {
                assert!(
                    script.contains(&serde_json::json!(text).to_string()),
                    "{text}"
                );
            }
            assert!(script.contains("navigator.language"));
        };
        assert_waiting_status(&startup);
        assert_eq!(
            startup.begin(Action::Open),
            Some(StartupStep::Connect(Intent::Open { data_dir: None }))
        );
        assert_waiting_status(&startup);
    }

    #[test]
    fn an_update_notice_holds_the_startup_page_until_the_user_continues() {
        // A running legacy service is ready, but the user should see its update instructions first.
        let notice = "请先更新旧安装。\n<提醒> 先运行 \"python3 install.py --update\"。";
        let tasks_url = Url::parse("http://127.0.0.1:49123/tasks").unwrap();
        let boot = Url::parse(BOOTSTRAP).unwrap();
        let proceed = bootstrap_action(&boot.join("continue").unwrap()).unwrap();
        for (saved, expected) in [
            (None, "http://127.0.0.1:49123/tasks"),
            (
                Some("/projects/p-1?view=lanes#active"),
                "http://127.0.0.1:49123/projects/p-1?view=lanes#active",
            ),
        ] {
            let mut state = Startup::Initial;
            assert_eq!(state.begin(proceed), None);
            assert_eq!(
                state.begin(Action::Open),
                Some(StartupStep::Connect(Intent::Open { data_dir: None }))
            );
            let connection = Connection {
                tasks_url: tasks_url.clone(),
                notice: Some(notice.into()),
            };
            assert_eq!(state.complete(Ok(connection), saved), None);
            assert!(state.dashboard().is_none());

            for action in [Action::Open, Action::Resume, Action::ChooseData(0)] {
                assert_eq!(state.begin(action), None);
            }
            let script = state
                .script()
                .expect("the notice remains on the startup page");
            assert!(script.contains(&serde_json::json!(notice).to_string()));
            assert!(!script.contains(ENGLISH_WAITING_STATUS));

            let expected = Url::parse(expected).unwrap();
            assert_eq!(
                state.begin(proceed),
                Some(StartupStep::Navigate(expected.clone()))
            );
            assert_eq!(state.dashboard(), Some(&expected));
            assert_eq!(state.begin(proceed), None);
        }
        for invalid in [
            boot.join("continue/0").unwrap(),
            boot.join("continue?url=https://example.test").unwrap(),
            Url::parse("http://127.0.0.1:49123/continue").unwrap(),
        ] {
            assert_eq!(bootstrap_action(&invalid), None);
        }
    }

    #[test]
    fn a_connection_without_a_notice_opens_the_task_wall_immediately() {
        let mut state = Startup::Connecting;
        let tasks_url = Url::parse("http://127.0.0.1:49123/tasks").unwrap();
        let connection = Connection {
            tasks_url: tasks_url.clone(),
            notice: None,
        };
        assert_eq!(state.complete(Ok(connection), None), Some(tasks_url));
        assert!(state.script().is_none());
    }

    #[test]
    fn only_a_user_can_resume_the_paused_service() {
        let boot = Url::parse(BOOTSTRAP).unwrap();
        assert_eq!(
            bootstrap_action(&boot.join("resume").unwrap()),
            Some(Action::Resume)
        );
        let mut state = Startup::Awaiting(StartupError::Paused("fixture".into()));
        assert_eq!(state.begin(Action::Open), None);
        assert_eq!(state.begin(Action::ChooseData(0)), None);
        assert_eq!(
            state.begin(Action::Resume),
            Some(StartupStep::Connect(Intent::Resume))
        );
        assert_eq!(state.begin(Action::Resume), None);
        let mut initial = Startup::Initial;
        assert_eq!(initial.begin(Action::Resume), None);
    }

    #[test]
    fn only_the_bootstrap_page_can_request_a_retry_or_database_choice() {
        let boot = Url::parse(BOOTSTRAP).unwrap();
        assert_eq!(
            bootstrap_action(&boot.join("retry").unwrap()),
            Some(Action::Open)
        );
        assert_eq!(
            bootstrap_action(&Url::parse("http://127.0.0.1:49123/choose-data/0").unwrap()),
            None
        );
        for invalid in [
            "choose-data/2",
            "choose-data/0?data-dir=/tmp",
            "choose-data/0/extra",
            "install",
            "install/0",
            "on-demand",
            "on-demand/1",
        ] {
            assert_eq!(bootstrap_action(&boot.join(invalid).unwrap()), None);
        }
    }
}
