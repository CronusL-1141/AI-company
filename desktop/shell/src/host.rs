use serde::Deserialize;
use std::{
    path::{Path, PathBuf},
    process::Command,
};
use url::{Host, Url};

const INVALID_REPLY: &str = "随应用附带的启动程序返回了无效结果。";

#[derive(Deserialize)]
struct Reply {
    ok: bool,
    url: Option<String>,
    message: String,
    notice: Option<String>,
    reason: Option<String>,
    candidates: Option<[DataCandidate; 2]>,
}

#[derive(Debug, Eq, PartialEq)]
pub struct Connection {
    pub tasks_url: Url,
    pub notice: Option<String>,
}

#[derive(Debug, Deserialize, Eq, PartialEq)]
pub struct DataCandidate {
    pub data_dir: PathBuf,
    pub database: PathBuf,
    pub size_bytes: u64,
    pub modified_at: String,
}

#[derive(Debug, Eq, PartialEq)]
pub enum Intent {
    Open { data_dir: Option<PathBuf> },
    Resume,
}

#[derive(Debug, Eq, PartialEq)]
pub enum StartupError {
    DataChoice(String, Box<[DataCandidate; 2]>),
    Paused(String),
    Failed(String),
}

pub struct DesktopHost {
    program: PathBuf,
    executable: PathBuf,
}

impl DesktopHost {
    pub fn new(resource_dir: &Path, executable: PathBuf) -> Self {
        let program = resource_dir
            .join("payload")
            .join(format!("aiteam-host{}", std::env::consts::EXE_SUFFIX));
        Self {
            program,
            executable,
        }
    }

    pub fn start(&self, intent: Intent) -> Result<Connection, StartupError> {
        let output = self.window_command(intent).output().map_err(|error| {
            StartupError::Failed(format!("无法运行随应用附带的启动程序：{error}"))
        })?;
        decode_reply(output.status.success(), &output.stdout)
    }

    fn window_command(&self, intent: Intent) -> Command {
        let mut command = Command::new(&self.program);
        command
            .arg("desktop-window")
            .arg("--executable")
            .arg(&self.executable);
        match intent {
            Intent::Open { data_dir } => {
                // The host applies the default login preference only on first installation.
                command.arg("--install").arg("--resident");
                if let Some(data_dir) = data_dir {
                    command.arg("--data-dir").arg(data_dir);
                }
            }
            Intent::Resume => {
                command.arg("--resume");
            }
        }
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            const CREATE_NO_WINDOW: u32 = 0x0800_0000;
            command.creation_flags(CREATE_NO_WINDOW);
        }
        command
    }
}

fn decode_reply(success: bool, stdout: &[u8]) -> Result<Connection, StartupError> {
    let invalid = || StartupError::Failed(INVALID_REPLY.into());
    let mut lines = std::str::from_utf8(stdout).map_err(|_| invalid())?.lines();
    let line = lines
        .next()
        .filter(|_| lines.next().is_none())
        .ok_or_else(invalid)?;
    let reply: Reply = serde_json::from_str(line).map_err(|_| invalid())?;
    match (success, reply) {
        (
            true,
            Reply {
                ok: true,
                url: Some(url),
                message,
                notice,
                ..
            },
        ) if message.is_empty() => {
            let tasks_url = loopback_tasks_url(&url)
                .ok_or_else(|| StartupError::Failed("启动程序返回的任务墙地址无效。".into()))?;
            let notice = notice.filter(|message| !message.trim().is_empty());
            Ok(Connection { tasks_url, notice })
        }
        (
            false,
            Reply {
                ok: false,
                message,
                reason: Some(reason),
                candidates,
                ..
            },
        ) if !message.trim().is_empty() && !reason.trim().is_empty() => {
            Err(match reason.as_str() {
                "data_conflict" => {
                    let options = candidates
                        .filter(|choices| {
                            choices[0].data_dir != choices[1].data_dir
                                && choices.iter().all(|candidate| {
                                    candidate.data_dir.is_absolute()
                                        && candidate.database.parent() == Some(&candidate.data_dir)
                                        && !candidate.modified_at.trim().is_empty()
                                })
                        })
                        .ok_or_else(invalid)?;
                    StartupError::DataChoice(message, Box::new(options))
                }
                "paused" => StartupError::Paused(message),
                _ => StartupError::Failed(message),
            })
        }
        _ => Err(invalid()),
    }
}

fn loopback_tasks_url(raw: &str) -> Option<Url> {
    if raw.chars().any(char::is_whitespace) || raw.contains('\\') {
        return None;
    }
    let authority = raw.strip_prefix("http://")?.strip_suffix("/tasks")?;
    let (_, port) = authority.rsplit_once(':')?;
    if authority.contains(['@', '/', '?', '#']) || port.parse::<u16>().ok()? == 0 {
        return None;
    }

    let url = Url::parse(raw).ok()?;
    let loopback = match url.host()? {
        Host::Domain(name) => name == "localhost",
        Host::Ipv4(address) => address.is_loopback(),
        Host::Ipv6(address) => {
            address.is_loopback()
                || address
                    .to_ipv4_mapped()
                    .is_some_and(|ipv4| ipv4.is_loopback())
        }
    };
    (loopback && url.path() == "/tasks" && url.query().is_none() && url.fragment().is_none())
        .then_some(url)
}
#[cfg(test)]
mod tests {
    use super::{decode_reply, DesktopHost, StartupError};
    use crate::bootstrap::{bootstrap_action, Action, Startup, StartupStep, BOOTSTRAP};
    use std::{
        ffi::{OsStr, OsString},
        path::Path,
    };

    fn window_options(startup: &mut Startup, action: Action) -> Vec<OsString> {
        let executable = std::env::temp_dir().join("AI Team OS");
        let host = DesktopHost::new(Path::new("Resources"), executable.clone());
        let Some(StartupStep::Connect(intent)) = startup.begin(action) else {
            panic!("{action:?} must start the host");
        };
        let command = host.window_command(intent);
        let mut args = command.get_args();
        assert_eq!(args.next(), Some(OsStr::new("desktop-window")));
        assert_eq!(args.next(), Some(OsStr::new("--executable")));
        assert_eq!(args.next(), Some(executable.as_os_str()));
        args.map(OsStr::to_os_string).collect()
    }

    #[test]
    fn first_open_uses_the_default_installation_and_opens_the_task_wall() {
        // Given a newly opened window, the host receives the default installation request.
        let mut startup = Startup::Initial;
        assert_eq!(
            window_options(&mut startup, Action::Open),
            ["--install", "--resident"],
        );
        assert_eq!(startup.begin(Action::Open), None);

        // A successful first open lands on the task wall without a button click.
        let reply = decode_reply(
            true,
            br#"{"ok":true,"url":"http://127.0.0.1:49123/tasks","message":""}"#,
        );
        let page = startup.complete(reply, None).expect("task wall URL");
        assert_eq!(page.as_str(), "http://127.0.0.1:49123/tasks");
    }

    #[test]
    fn ready_window_opens_the_host_tasks_page() {
        // Given the bundled host starts a ready local API, the default view uses its task wall.
        let connection = decode_reply(
            true,
            br#"{"ok":true,"url":"http://127.0.0.1:49123/tasks","message":""}"#,
        )
        .unwrap();
        assert_eq!(
            connection.tasks_url.as_str(),
            "http://127.0.0.1:49123/tasks"
        );
        assert_eq!(connection.notice, None);
    }

    #[test]
    fn forwards_update_instructions_from_a_successful_host_reply() {
        // Given the desktop connects to an existing older service,
        // the host's successful reply still carries the update instructions.
        let notice = "请先更新旧安装。";
        let reply = serde_json::json!({
            "ok": true, "url": "http://127.0.0.1:49123/tasks", "message": "", "notice": notice,
        });
        let connection = decode_reply(true, reply.to_string().as_bytes()).unwrap();
        assert_eq!(
            connection.tasks_url.as_str(),
            "http://127.0.0.1:49123/tasks"
        );
        assert_eq!(connection.notice.as_deref(), Some(notice));
    }

    #[test]
    fn a_notice_does_not_allow_a_nonlocal_tasks_url() {
        let reply = br#"{"ok":true,"url":"http://example.test:49123/tasks","message":"","notice":"Update the existing installation."}"#;
        assert!(matches!(
            decode_reply(true, reply),
            Err(StartupError::Failed(_))
        ));
    }

    #[test]
    fn presents_paused_service_separately_from_retryable_host_failures() {
        let paused = br#"{"ok":false,"reason":"paused","message":"Paused."}"#;
        assert_eq!(
            decode_reply(false, paused),
            Err(StartupError::Paused("Paused.".into()))
        );
        let failure = br#"{"ok":false,"reason":"port_in_use","message":"Port already in use."}"#;
        assert_eq!(
            decode_reply(false, failure),
            Err(StartupError::Failed("Port already in use.".into()))
        );
        assert!(matches!(
            decode_reply(true, failure),
            Err(StartupError::Failed(_))
        ));
    }

    #[test]
    fn retry_opens_normally_and_explicit_resume_does_not_request_installation() {
        let boot = url::Url::parse(BOOTSTRAP).unwrap();
        let cases: [(&[u8], &str, &[&str]); 2] = [
            (
                br#"{"ok":false,"reason":"port_in_use","message":"Port already in use."}"#,
                "retry",
                &["--install", "--resident"],
            ),
            (
                br#"{"ok":false,"reason":"paused","message":"Paused."}"#,
                "resume",
                &["--resume"],
            ),
        ];
        for (reply, link, options) in cases {
            let mut startup = Startup::Initial;
            startup.begin(Action::Open).expect("first open");
            assert_eq!(startup.complete(decode_reply(false, reply), None), None);

            let action = bootstrap_action(&boot.join(link).unwrap()).expect("startup action");
            assert_eq!(window_options(&mut startup, action), options, "{link}");
        }
    }

    #[test]
    fn choosing_a_database_passes_its_exact_directory_to_the_host() {
        let absolute = std::env::temp_dir();
        let first = absolute.join("candidate 0");
        let second = absolute.join("candidate 1");
        let message = "找到了两份数据。请选择这次要打开的那一份，另一份会保留。";
        let reply = serde_json::json!({
            "ok": false, "reason": "data_conflict", "message": message,
            "candidates": [
                {"data_dir": first, "database": first.join("aiteam.db"), "size_bytes": 8192,
                 "modified_at": "2026-12-14T00:00:00-08:00"},
                {"data_dir": second, "database": second.join("aiteam.db"), "size_bytes": 4096,
                 "modified_at": "2026-12-13T00:00:00-08:00"}
            ],
        });
        let Err(StartupError::DataChoice(description, candidates)) =
            decode_reply(false, reply.to_string().as_bytes())
        else {
            panic!("expected a choice between the detected databases");
        };
        assert_eq!(description, message);
        assert_eq!(candidates[0].data_dir, first);
        assert_eq!(candidates[0].size_bytes, 8192);
        assert_eq!(candidates[1].database, second.join("aiteam.db"));
        assert_eq!(candidates[1].modified_at, "2026-12-13T00:00:00-08:00");
        assert!(matches!(
            decode_reply(true, reply.to_string().as_bytes()),
            Err(StartupError::Failed(_))
        ));

        // The two links are available only for this conflict and each forwards its own directory.
        let boot = url::Url::parse(BOOTSTRAP).unwrap();
        let page = include_str!("../bootstrap/index.html");
        for (index, chosen) in [first, second].iter().enumerate() {
            let link = format!("choose-data/{index}");
            assert!(page.contains(&format!("href=\"{link}\"")));
            let action = bootstrap_action(&boot.join(&link).unwrap()).expect("database choice");
            let mut startup = Startup::Initial;
            assert_eq!(startup.begin(action), None);
            startup.begin(Action::Open).expect("first open");
            let outcome = decode_reply(false, reply.to_string().as_bytes());
            assert_eq!(startup.complete(outcome, None), None);
            let script = startup.script().expect("database choice stays visible");
            for text in [
                message,
                "Found two databases. Choose one to open. Both will be kept.",
                "Use this database",
                " bytes · Modified ",
                " 字节 · 修改于 ",
            ] {
                assert!(script.contains(text), "{text}");
            }
            assert_eq!(
                window_options(&mut startup, action),
                [
                    OsStr::new("--install"),
                    OsStr::new("--resident"),
                    OsStr::new("--data-dir"),
                    chosen.as_os_str(),
                ],
            );
            assert_eq!(startup.begin(action), None);
        }

        let no_candidates =
            br#"{"ok":false,"reason":"data_conflict","message":"Choose existing data."}"#;
        assert!(matches!(
            decode_reply(false, no_candidates),
            Err(StartupError::Failed(_))
        ));
    }

    #[test]
    fn accepts_an_explicit_nonzero_loopback_http_port_without_credentials() {
        for raw in [
            "http://localhost:45000/tasks",
            "http://127.12.12.12:80/tasks",
            "http://[::1]:45000/tasks",
            "http://[::ffff:127.0.0.1]:45000/tasks",
        ] {
            let reply = serde_json::json!({"ok": true, "url": raw, "message": ""});
            assert!(
                decode_reply(true, reply.to_string().as_bytes()).is_ok(),
                "{raw}"
            );
        }

        for raw in [
            "http://127.0.0.1/tasks",
            "http://127.0.0.1:0/tasks",
            "http://127.0.0.1:65536/tasks",
            "http://127.0.0.1:45000/settings",
            "http://127.0.0.1:45000/tasks#",
            "http://127.0.0.1:45000/tasks?project=a",
            "http://user:password@127.0.0.1:45000/tasks",
            "http://@127.0.0.1:45000/tasks",
            "https://127.0.0.1:45000/tasks",
            "http://127.0.0.1.example.test:45000/tasks",
            "http://[::2]:45000/tasks",
            "http://192.0.2.2:45000/tasks",
            "http://localhost:45000/\tasks",
            "http://localhost:45000/../tasks",
        ] {
            let reply = serde_json::json!({"ok": true, "url": raw, "message": ""});
            assert!(
                decode_reply(true, reply.to_string().as_bytes()).is_err(),
                "{raw}"
            );
        }
    }

    #[test]
    fn requires_one_utf8_json_line_and_matching_exit_status() {
        let ready = br#"{"ok":true,"url":"http://localhost:45000/tasks","message":""}"#;
        assert!(decode_reply(false, ready).is_err());
        assert!(decode_reply(true, &[0xff]).is_err());
        let with_log = [b"some logging\n".as_slice(), ready].concat();
        assert!(decode_reply(true, &with_log).is_err());
        let crlf = [ready.as_slice(), b"\r\n"].concat();
        assert!(decode_reply(true, &crlf).is_ok());
    }
}
