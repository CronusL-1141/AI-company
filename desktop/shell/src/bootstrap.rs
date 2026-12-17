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
    Install {
        login: bool,
        candidate: Option<usize>,
    },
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
    let action = url.as_str().strip_prefix(BOOTSTRAP)?;
    let (action, candidate) = match action.split_once('/') {
        None => (action, None),
        Some((action, "0")) => (action, Some(0)),
        Some((action, "1")) => (action, Some(1)),
        _ => return None,
    };
    match (action, candidate) {
        ("retry", None) => Some(Action::Open),
        ("install" | "on-demand", candidate) => Some(Action::Install {
            login: action == "install",
            candidate,
        }),
        ("resume", None) => Some(Action::Resume),
        ("continue", None) => Some(Action::Continue),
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
                Intent::Open
            }
            (Startup::Awaiting(StartupError::Paused(_)), Action::Resume) => Intent::Resume,
            (
                Startup::Awaiting(StartupError::SetupRequired(_)),
                Action::Install {
                    login,
                    candidate: None,
                },
            ) => Intent::Install {
                login,
                data_dir: None,
            },
            (
                Startup::Awaiting(StartupError::DataChoice(_, choices)),
                Action::Install {
                    login,
                    candidate: Some(index),
                },
            ) => Intent::Install {
                login,
                data_dir: Some(choices.get(index)?.data_dir.clone()),
            },
            _ => return None,
        };
        *self = Startup::Connecting;
        Some(StartupStep::Connect(intent))
    }

    pub fn script(&self) -> Option<String> {
        let (message, action, choices) = match self {
            Startup::Awaiting(StartupError::Failed(message)) => {
                (message.as_str(), Some("retry"), None)
            }
            Startup::Awaiting(StartupError::Paused(message)) => {
                (message.as_str(), Some("resume"), None)
            }
            Startup::Awaiting(StartupError::SetupRequired(message)) => {
                (message.as_str(), Some("install"), None)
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
                (message.as_str(), None, Some(serde_json::json!(details)))
            }
            Startup::AwaitingContinue { notice, .. } => (notice.as_str(), Some("continue"), None),
            Startup::Initial | Startup::Connecting => {
                ("正在连接本机服务…第一次打开可能需要一两分钟。", None, None)
            }
            Startup::Ready(_) => return None,
        };
        let message = serde_json::json!(message);
        let action = serde_json::json!(action);
        let choices = choices.unwrap_or(serde_json::Value::Null);
        Some(format!(
            r#"((visibleAction, choices) => {{
            document.getElementById('startup-status').textContent = {message};
            for (const action of ['retry', 'install', 'resume', 'continue']) {{
                document.getElementById('startup-' + action).hidden = action !== visibleAction;
            }}
            document.getElementById('startup-login-note').hidden = !(visibleAction === 'install' || choices);
            document.getElementById('startup-data-choice').hidden = !choices;
            choices?.forEach(([path, bytes, mtime], index) => {{
                document.getElementById('candidate-path-' + index).textContent = path;
                document.getElementById('candidate-details-' + index).textContent =
                    bytes + ' 字节 · 修改于 ' + mtime;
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
    use crate::host::DataCandidate;

    const INSTALL: Action = Action::Install {
        login: true,
        candidate: None,
    };
    const ON_DEMAND: Action = Action::Install {
        login: false,
        candidate: None,
    };
    const WAITING_STATUS: &str = "正在连接本机服务…第一次打开可能需要一两分钟。";

    #[test]
    fn startup_waiting_page_explains_the_first_open_delay() {
        // Given the window has just opened, the initial page already shows the wait estimate.
        let page = include_str!("../bootstrap/index.html");
        assert!(page.contains(&format!(r#"role="status">{WAITING_STATUS}</p>"#)));
    }

    #[test]
    fn startup_waiting_status_keeps_the_first_open_delay_while_connecting() {
        // When the window starts connecting, the wait estimate remains visible.
        let mut startup = Startup::Initial;
        let expected = serde_json::json!(WAITING_STATUS).to_string();
        assert!(startup.script().unwrap().contains(&expected));
        assert_eq!(
            startup.begin(Action::Open),
            Some(StartupStep::Connect(Intent::Open))
        );
        assert!(startup.script().unwrap().contains(&expected));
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
                Some(StartupStep::Connect(Intent::Open))
            );
            let connection = Connection {
                tasks_url: tasks_url.clone(),
                notice: Some(notice.into()),
            };
            assert_eq!(state.complete(Ok(connection), saved), None);
            assert!(state.dashboard().is_none());

            for action in [Action::Open, Action::Resume, INSTALL, ON_DEMAND] {
                assert_eq!(state.begin(action), None);
            }
            let script = state
                .script()
                .expect("the notice remains on the startup page");
            assert!(script.contains(&serde_json::json!(notice).to_string()));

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
    fn install_requires_its_own_action_after_the_host_reports_setup_required() {
        let mut state = Startup::Initial;
        assert_eq!(state.begin(INSTALL), None);
        assert_eq!(
            state.begin(Action::Open),
            Some(StartupStep::Connect(Intent::Open))
        );
        assert_eq!(state.begin(Action::Open), None);
        assert_eq!(state.begin(INSTALL), None);

        let mut state = Startup::Awaiting(StartupError::SetupRequired("fixture".into()));
        assert_eq!(state.begin(Action::Open), None);
        assert_eq!(
            state.begin(INSTALL),
            Some(StartupStep::Connect(Intent::Install {
                login: true,
                data_dir: None
            }))
        );
        assert_eq!(state.begin(INSTALL), None);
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
        assert_eq!(state.begin(INSTALL), None);
        assert_eq!(
            state.begin(Action::Resume),
            Some(StartupStep::Connect(Intent::Resume))
        );
        assert_eq!(state.begin(Action::Resume), None);
        let mut initial = Startup::Initial;
        assert_eq!(initial.begin(Action::Resume), None);
        let mut fresh = Startup::Awaiting(StartupError::SetupRequired("fixture".into()));
        assert_eq!(
            fresh.begin(ON_DEMAND),
            Some(StartupStep::Connect(Intent::Install {
                login: false,
                data_dir: None
            }))
        );
    }

    #[test]
    fn only_the_bootstrap_page_can_request_a_retry_or_install() {
        let boot = Url::parse(BOOTSTRAP).unwrap();
        assert_eq!(
            bootstrap_action(&boot.join("retry").unwrap()),
            Some(Action::Open)
        );
        assert_eq!(
            bootstrap_action(&boot.join("install").unwrap()),
            Some(INSTALL)
        );
        assert_eq!(
            bootstrap_action(&boot.join("install?automatic=1").unwrap()),
            None
        );
        assert_eq!(
            bootstrap_action(&Url::parse("http://127.0.0.1:49123/install/0").unwrap()),
            None
        );
    }

    #[test]
    fn install_actions_accept_only_the_listed_candidates() {
        let boot = Url::parse(BOOTSTRAP).unwrap();
        let paths = [
            std::env::temp_dir().join("library 0"),
            std::env::temp_dir().join("第二 库"),
        ];
        for (action, index, login) in [("install/0", 0, true), ("on-demand/1", 1, false)] {
            let action = bootstrap_action(&boot.join(action).unwrap()).unwrap();
            let mut fresh = Startup::Awaiting(StartupError::SetupRequired("fixture".into()));
            assert_eq!(fresh.begin(action), None);
            let choices = paths.clone().map(|data_dir| DataCandidate {
                database: data_dir.join("aiteam.db"),
                data_dir,
                size_bytes: 4096,
                modified_at: "2026-12-14T00:00:00-08:00".into(),
            });
            let mut state = Startup::Awaiting(StartupError::DataChoice(
                "fixture".into(),
                Box::new(choices),
            ));
            assert_eq!(state.begin(INSTALL), None);
            assert_eq!(state.begin(ON_DEMAND), None);
            assert_eq!(
                state.begin(action),
                Some(StartupStep::Connect(Intent::Install {
                    login,
                    data_dir: Some(paths[index].clone())
                }))
            );
            assert_eq!(state.begin(action), None);
        }
        for invalid in [
            "install/../../other",
            "on-demand/2",
            "install/0?data-dir=/tmp",
            "install/0/extra",
        ] {
            assert_eq!(bootstrap_action(&boot.join(invalid).unwrap()), None);
        }
    }
}
