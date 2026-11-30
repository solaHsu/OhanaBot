#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdout, Command, Stdio};
use std::sync::Mutex;
use tauri::Manager;

fn bridge_paths(app: &tauri::AppHandle) -> Result<(PathBuf, PathBuf), String> {
    let source = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let resources = app.path().resource_dir().ok().map(|path| path.join("python"));
    let packaged = resources.filter(|path| path.join("bot/apps/desktop.py").is_file());

    if let Some(packaged) = packaged.filter(|_| !cfg!(debug_assertions)) {
        let data = app.path().app_local_data_dir().map_err(|error| error.to_string())?;
        Ok((packaged, data.join("local-chat.sqlite3")))
    } else if source.join("bot/apps/desktop.py").is_file() {
        Ok((source.clone(), source.join("runtime/local-chat.sqlite3")))
    } else {
        Err("找不到 Ohana 的 Python 后端".into())
    }
}

struct Bridge {
    child: Child,
    output: BufReader<ChildStdout>,
}

impl Bridge {
    fn start(source: PathBuf, database: PathBuf) -> Result<Self, String> {
        let python = std::env::var_os("OHANA_PYTHON").unwrap_or_else(|| "python".into());
        let mut command = Command::new(python);
        command
            .args(["-B", "-m", "bot.apps.desktop", "--serve", "--db"])
            .arg(database)
            .current_dir(source)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());

        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(0x08000000); // CREATE_NO_WINDOW
        }

        let mut child = command.spawn().map_err(|error| format!("无法启动 Python 后端：{error}"))?;
        let output = BufReader::new(child.stdout.take().ok_or("无法打开 Python 输出管道")?);
        Ok(Self { child, output })
    }

    fn request(&mut self, request: &Value) -> Result<Value, String> {
        let input = self.child.stdin.as_mut().ok_or("无法打开 Python 输入管道")?;
        let mut line = serde_json::to_vec(request).map_err(|error| error.to_string())?;
        line.push(b'\n');
        input.write_all(&line).and_then(|_| input.flush()).map_err(|_| "Python 后端已断开")?;

        let mut response = String::new();
        if self.output.read_line(&mut response).map_err(|_| "无法读取 Python 后端响应")? == 0 {
            return Err("Python 后端退出。请核对 Python 3.11+ 和 OHANA_PYTHON 配置".into());
        }
        serde_json::from_str(&response).map_err(|_| "Python 后端返回了无效数据".into())
    }
}

#[tauri::command]
async fn desktop_request(app: tauri::AppHandle, action: String, payload: Value) -> Result<Value, String> {
    if !matches!(action.as_str(), "load" | "send" | "save_app" | "open_chat" | "restore_chat"
        | "app_status" | "connect_app" | "disconnect_app") {
        return Err("未知的桌面操作".into());
    }
    let request = json!({"action": action, "payload": payload});
    let (source, default_database) = bridge_paths(&app)?;
    let database = std::env::var_os("OHANA_DESKTOP_DB")
        .filter(|path| !path.is_empty())
        .map(PathBuf::from)
        .unwrap_or(default_database);
    tauri::async_runtime::spawn_blocking(move || {
        let state = app.state::<Mutex<Option<Bridge>>>();
        let mut slot = state.lock().map_err(|_| "无法访问 Python 后端")?;
        if slot.is_none() {
            *slot = Some(Bridge::start(source, database)?);
        }
        let result = slot.as_mut().unwrap().request(&request);
        if result.is_err() {
            *slot = None;
        }
        result
    })
        .await
        .map_err(|error| error.to_string())?
}

fn main() {
    tauri::Builder::default()
        .manage(Mutex::new(None::<Bridge>))
        .invoke_handler(tauri::generate_handler![desktop_request])
        .run(tauri::generate_context!())
        .expect("Ohana desktop failed to start");
}
