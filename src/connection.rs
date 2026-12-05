use crate::model::Server;
use anyhow::{Context, Result};
#[cfg(feature = "desktop")]
use eframe::egui;
use russh::{client, ChannelMsg};
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    sync::{mpsc, Arc},
    time::Duration,
};
use tokio::sync::{mpsc as async_mpsc, oneshot};
use zeroize::Zeroizing;

pub enum Event {
    Epoch {
        server: String,
        generation: u64,
        event: Box<Event>,
    },
    Trust {
        server: String,
        fingerprint: String,
        answer: oneshot::Sender<bool>,
    },
    Data {
        server: String,
        value: Value,
    },
    Error {
        server: String,
        message: String,
    },
    Disconnected {
        server: String,
    },
    Files {
        server: String,
        sid: String,
        paths: Vec<std::path::PathBuf>,
    },
    #[cfg(feature = "desktop")]
    Images {
        server: String,
        sid: String,
        images: Vec<crate::images::Attachment>,
        errors: Vec<String>,
    },
    Password {
        server: Server,
        password: Option<String>,
    },
}
#[derive(Clone)]
pub struct Bus {
    pub tx: mpsc::Sender<Event>,
    #[cfg(feature = "desktop")]
    pub ctx: egui::Context,
    epoch: Option<(String, u64)>,
}
impl Bus {
    pub fn send(&self, event: Event) {
        let event = if let Some((server, generation)) = &self.epoch {
            Event::Epoch {
                server: server.clone(),
                generation: *generation,
                event: Box::new(event),
            }
        } else {
            event
        };
        let _ = self.tx.send(event);
        #[cfg(feature = "desktop")]
        self.ctx.request_repaint();
    }
}
pub struct Controller {
    pub runtime: tokio::runtime::Runtime,
    channels: HashMap<String, async_mpsc::UnboundedSender<Value>>,
    pub bus: Bus,
    generations: HashMap<String, u64>,
}
impl Controller {
    #[doc(hidden)]
    pub fn mock_host(&mut self, id: &str) -> async_mpsc::UnboundedReceiver<Value> {
        let (tx, rx) = async_mpsc::unbounded_channel();
        self.channels.insert(id.into(), tx);
        rx
    }
    #[cfg(feature = "desktop")]
    pub fn new(ctx: egui::Context) -> (Self, mpsc::Receiver<Event>) {
        let (mut controller, rx) = Self::headless();
        controller.bus.ctx = ctx;
        (controller, rx)
    }
    pub fn headless() -> (Self, mpsc::Receiver<Event>) {
        let (tx, rx) = mpsc::channel();
        let runtime = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()
            .expect("async runtime");
        (
            Self {
                runtime,
                channels: HashMap::new(),
                generations: HashMap::new(),
                bus: Bus {
                    tx,
                    #[cfg(feature = "desktop")]
                    ctx: egui::Context::default(),
                    epoch: None,
                },
            },
            rx,
        )
    }
    pub fn connect(&mut self, server: Server, password: String) {
        if server.remember && server.fingerprint.is_some() {
            let profile = server.clone();
            std::thread::spawn(move || {
                if crate::storage::password(&format!("phone-tests:{}", profile.id)).is_some() {
                    let _ = crate::phone_tests::start_from_ui(&profile);
                }
            });
        }
        self.connect_with_worker(server, password, None);
    }
    pub(crate) fn connect_with_worker(&mut self, server: Server, password: String, worker: Option<Zeroizing<String>>) {
        self.disconnect(&server.id);
        let (tx, rx) = async_mpsc::unbounded_channel();
        self.channels.insert(server.id.clone(), tx);
        let mut bus = self.bus.clone();
        bus.epoch = Some((server.id.clone(), self.generations[&server.id]));
        self.runtime.spawn(async move {
            let id = server.id.clone();
            if let Err(error) = run(server, Zeroizing::new(password), bus.clone(), rx, worker).await {
                bus.send(Event::Error {
                    server: id.clone(),
                    message: format!("{error:#}"),
                });
            }
            bus.send(Event::Disconnected { server: id });
        });
    }
    pub fn send(&self, server: &str, value: Value) -> bool {
        self.channels
            .get(server)
            .is_some_and(|c| c.send(value).is_ok())
    }
    pub fn download_artifact(&self, server: &str, path: &str, cwd: &str) -> Option<String> {
        let id = uuid::Uuid::new_v4().to_string();
        self.send(
            server,
            json!({"op":"_artifact_download","id":id,"path":path,"cwd":cwd}),
        )
        .then_some(id)
    }
    #[cfg(feature = "desktop")]
    pub fn approve_desktop(&self, server: &str, request: &Value) {
        let Some(sender) = self.channels.get(server).cloned() else {
            return;
        };
        let id = request["id"].as_str().unwrap_or("").to_owned();
        if request["tool"] == "download_file" {
            let name = crate::desktop::file_name(
                request["input"]["name"].as_str().unwrap_or("download.bin"),
            );
            let workspace = request["local_workspace"]
                .as_str()
                .map(std::path::PathBuf::from);
            self.runtime.spawn(async move {
                let mut dialog = rfd::AsyncFileDialog::new();
                if let Some(workspace) = workspace {
                    dialog = dialog.set_directory(workspace);
                }
                let target = dialog
                    .set_title("Сохранить файл с сервера")
                    .set_file_name(name)
                    .save_file()
                    .await;
                let value = match target {
                    Some(target) => json!({"op":"_desktop_approve","id":id,"target":target.path()}),
                    None => json!({"op":"_desktop_deny","id":id}),
                };
                let _ = sender.send(value);
            });
        } else {
            let _ = sender.send(json!({"op":"_desktop_approve","id":id}));
        }
    }
    pub fn disconnect(&mut self, server: &str) {
        if let Some(sender) = self.channels.remove(server) {
            let _ = sender.send(json!({"op":"_disconnect"}));
        }
        *self.generations.entry(server.into()).or_default() += 1;
    }
    pub fn is_current(&self, server: &str, generation: u64) -> bool {
        self.generations.get(server).copied() == Some(generation)
    }
}
struct Handler {
    server: String,
    expected: Option<String>,
    bus: Bus,
}
impl client::Handler for Handler {
    type Error = russh::Error;
    async fn check_server_key(
        &mut self,
        key: &russh::keys::PublicKeyOrCertificate,
    ) -> Result<bool, Self::Error> {
        let fingerprint = key
            .public_key()
            .fingerprint(russh::keys::HashAlg::Sha256)
            .to_string();
        if let Some(expected) = &self.expected {
            if expected == &fingerprint {
                return Ok(true);
            }
            self.bus.send(Event::Error{server:self.server.clone(),message:format!("Ключ сервера изменился. Ожидался {expected}, получен {fingerprint}. Проверь сервер перед изменением подключения.")});
            return Ok(false);
        }
        let (tx, rx) = oneshot::channel();
        self.bus.send(Event::Trust {
            server: self.server.clone(),
            fingerprint,
            answer: tx,
        });
        Ok(tokio::time::timeout(Duration::from_secs(180), rx)
            .await
            .ok()
            .and_then(Result::ok)
            .unwrap_or(false))
    }
}
pub fn shell_quote(s: &str) -> String {
    format!("'{}'", s.replace('\'', "'\\''"))
}
async fn run(
    server: Server,
    password: Zeroizing<String>,
    bus: Bus,
    mut requests: async_mpsc::UnboundedReceiver<Value>,
    worker: Option<Zeroizing<String>>,
) -> Result<()> {
    let config = Arc::new(client::Config {
        inactivity_timeout: None,
        keepalive_interval: Some(Duration::from_secs(20)),
        keepalive_max: 3,
        ..Default::default()
    });
    let stream = tokio::time::timeout(
        Duration::from_secs(15),
        tokio::net::TcpStream::connect((server.host.as_str(), server.port)),
    )
    .await
    .context("Сервер не ответил за 15 секунд.")?
    .context("Не удалось подключиться. Проверь адрес и порт.")?;
    let handler = Handler {
        server: server.id.clone(),
        expected: server.fingerprint.clone(),
        bus: bus.clone(),
    };
    let mut session = client::connect_stream(config, stream, handler)
        .await
        .context("Не удалось установить защищённое подключение.")?;
    let auth = tokio::time::timeout(
        Duration::from_secs(25),
        session.authenticate_password(&server.user, password.as_str()),
    )
    .await
    .context("Сервер не ответил при входе.")??;
    anyhow::ensure!(auth.success(), "Сервер не принял логин или пароль.");
    drop(password);
    let mut channel = session.channel_open_session().await?;
    let helper = if worker.is_some() { include_str!("../bridge/phone_worker.py").to_owned() } else { format!(
        "DESKTOP_SOURCE = {}\nBOARD_SOURCE = {}\nCLUSTER_SOURCE = {}\nATTACHMENTS_SOURCE = {}\nAPI_SOURCE = {}\nCODEX_SOURCE = {}\nAGY_SOURCE = {}\nINSTALLER_SOURCE = {}\nAUTH_SOURCE = {}\nBROWSER_SOURCE = {}\nAPI_DEFAULT = {}\nDEFAULT_BACKEND = {}\n{}",
        serde_json::to_string(include_str!("../bridge/desktop_mcp.py"))?,
        serde_json::to_string(include_str!("../bridge/board.py"))?,
        serde_json::to_string(include_str!("../bridge/cluster_mcp.py"))?,
        serde_json::to_string(include_str!("../bridge/attachments.py"))?,
        serde_json::to_string(include_str!("../bridge/api_engine.py"))?,
        serde_json::to_string(include_str!("../bridge/codex_engine.py"))?,
        serde_json::to_string(include_str!("../bridge/agy_engine.py"))?,
        serde_json::to_string(include_str!("../bridge/agent_installer.py"))?,
        serde_json::to_string(include_str!("../bridge/auth_flow.py"))?,
        serde_json::to_string(include_str!("../bridge/remote_browser.py"))?,
        if server.effective_backend() == "api" { "True" } else { "False" },
        serde_json::to_string(server.effective_backend())?,
        include_str!("../bridge/relay_bridge.py")
    ) };
    channel
        .exec(
            true,
            format!(
                "python3 -u -c {}",
                shell_quote(&format!(
                    "import sys; RELAY_SOURCE = sys.stdin.buffer.read({}); exec(compile(RELAY_SOURCE, '<relay>', 'exec'))",
                    helper.len()
                ))
            ),
        )
        .await?;
    // Source travels over stdin: growing the bundled helper cannot exceed the
    // server shell's per-argument limit. Later bytes are the normal JSON protocol.
    channel.data(helper.as_bytes()).await?;
    let (local_tx, mut local_rx) = async_mpsc::unbounded_channel::<Value>();
    let mut desktop =
        crate::desktop::Desktop::new(local_tx.clone(), bus.clone(), server.id.clone());
    let mut gate = crate::phone_tests::Gate::default();
    if worker.is_some() {
        desktop.local(&json!({"op":"_tests_policy","mode":if server.tests == "off" { "off" } else { "auto" }}));
        if server.local_control {
            desktop.local(&json!({"op":"_desktop_workspace","path":server.local_workspace}));
        }
    }
    let mut uploads: HashMap<String, (String, oneshot::Sender<()>)> = HashMap::new();
    let mut buffer = Vec::new();
    let mut stderr = String::new();
    let mut greeted = false;
    let deadline = tokio::time::sleep(Duration::from_secs(35));
    tokio::pin!(deadline);
    loop {
        tokio::select! {
            Some(mut value)=local_rx.recv()=>{
                if matches!(value["op"].as_str(), Some("_attachment_ready" | "_attachment_failed")) {
                    let sid = value["sid"].as_str().unwrap_or("").to_owned();
                    if !uploads.get(&sid).is_some_and(|(token, _)| value["token"] == *token) { continue; }
                    uploads.remove(&sid);
                    if value["op"] == "_attachment_failed" {
                        crate::uploads::failure(&bus, &server.id, &sid, value["message"].as_str().unwrap_or("Не удалось передать файлы."));
                        continue;
                    }
                    value = value["request"].take();
                    if value["op"] == "_upload_probe" {
                        bus.send(Event::Data {server:server.id.clone(),value:json!({"type":"attachment_probe","sid":sid,"files":value["files"]})});
                        continue;
                    }
                    let mut encoded = serde_json::to_vec(&value)?;
                    encoded.push(b'\n');
                    channel.data(&encoded[..]).await?;
                    bus.send(Event::Data {server:server.id.clone(),value:json!({"type":"upload_complete","sid":sid})});
                    continue;
                }
                if desktop.local(&value){continue;}
                let mut encoded=serde_json::to_vec(&value)?;encoded.push(b'\n');channel.data(&encoded[..]).await?;
            },
            _=&mut deadline, if !greeted => anyhow::bail!("Не удалось запустить помощник. На сервере нужен Python 3 и выбранный агент (Claude Code, Codex, AGY или API)."),
            request=requests.recv()=>match request {
                Some(value)=>{
                    if value["op"]=="_disconnect"{let _=channel.eof().await;break;}
                    if value["op"] == "stop" {
                        let sid = value["sid"].as_str().unwrap_or("");
                        if let Some((_, cancel)) = uploads.remove(sid) {
                            let _ = cancel.send(());
                            crate::uploads::failure(&bus, &server.id, sid, "Отправка файлов отменена. Сообщение сохранено.");
                            continue;
                        }
                    }
                    if crate::uploads::needed(&value) {
                        let sid = value["sid"].as_str().unwrap_or("").to_owned();
                        if uploads.contains_key(&sid) || uploads.len() >= 4 {
                            crate::uploads::failure(&bus, &server.id, &sid, "Дождись завершения текущей передачи файлов.");
                            continue;
                        }
                        let upload_channel = match session.channel_open_session().await {
                            Ok(channel) => channel,
                            Err(error) => {crate::uploads::failure(&bus, &server.id, &sid, error); continue;}
                        };
                        let (cancel, cancelled) = oneshot::channel();
                        let token = uuid::Uuid::new_v4().to_string();
                        uploads.insert(sid.clone(), (token.clone(), cancel));
                        let tx = local_tx.clone();
                        let upload_bus = bus.clone();
                        let host = server.id.clone();
                        tokio::spawn(async move {
                            let event = match crate::uploads::run(upload_channel, value, upload_bus, host, cancelled).await {
                                Ok(request) => json!({"op":"_attachment_ready","sid":sid,"token":token,"request":request}),
                                Err(error) => json!({"op":"_attachment_failed","sid":sid,"token":token,"message":format!("Не удалось передать файлы: {error:#}")}),
                            };
                            let _ = tx.send(event);
                        });
                        continue;
                    }
                    if desktop.local(&value) {
                        if worker.is_none() && matches!(value["op"].as_str(), Some("_desktop_workspace" | "_tests_policy")) {
                            let mut frame = serde_json::to_vec(&desktop.availability())?;
                            frame.push(b'\n');
                            channel.data(&frame[..]).await?;
                        }
                        continue;
                    }
                    let mut encoded=serde_json::to_vec(&value)?;encoded.push(b'\n');channel.data(&encoded[..]).await?;
                },
                None=>{let _=channel.eof().await;break;}
            },
            incoming=channel.wait()=>match incoming {
                Some(ChannelMsg::Data{data})=>{
                    buffer.extend_from_slice(&data);
                    anyhow::ensure!(buffer.len()<32*1024*1024,"Ответ сервера слишком большой.");
                    while let Some(end)=buffer.iter().position(|b|*b==b'\n') {
                        let line:Vec<_>=buffer.drain(..=end).collect();
                        let value:Value=serde_json::from_slice(&line).context("Сервер вернул некорректный ответ.")?;
                        if value["type"]=="hello" {greeted=true;}
                        if let Some(key) = worker.as_deref() {
                            match value["type"].as_str() {
                                Some("hello") if value.get("id").is_none() => bus.send(Event::Data{server:server.id.clone(),value}),
                                Some("phone_open") => { local_tx.send(gate.challenge()?)?; }
                                Some("phone_approved") => {
                                    match gate.approve(&value, key) {
                                        Ok(request) => {
                                            desktop.local(&json!({"op":"_desktop_policy","sid":request["sid"],"auto":true}));
                                            desktop.incoming(&request);
                                        }
                                        Err(error) => { local_tx.send(json!({"op":"phone_error","message":error.to_string()}))?; }
                                    }
                                }
                                _ if gate.permits(&value)? => { desktop.incoming(&value); }
                                _ => {}
                            }
                        } else if !desktop.incoming(&value){bus.send(Event::Data{server:server.id.clone(),value});}
                    }
                },
                Some(ChannelMsg::ExtendedData{data,..})=>{if stderr.len()<4000 {stderr.push_str(&String::from_utf8_lossy(&data));}},
                Some(ChannelMsg::ExitStatus{exit_status}) if exit_status!=0=>anyhow::bail!("Не удалось запустить помощник на сервере. {}",stderr.trim()),
                Some(ChannelMsg::Close)|None=>break,
                _=>{}
            }
        }
    }
    let _ = session
        .disconnect(russh::Disconnect::ByApplication, "Relay disconnected", "en")
        .await;
    Ok(())
}
/// Credentials come from stdin, never argv or files.
#[cfg(feature = "desktop")]
pub fn probe() -> Result<()> {
    use std::io::BufRead;
    let mut line = String::new();
    std::io::stdin().lock().read_line(&mut line)?;
    let value: Value = serde_json::from_str(&line)?;
    let profile: Server = serde_json::from_value(value["server"].clone())?;
    anyhow::ensure!(
        profile.fingerprint.is_some(),
        "Probe requires a known fingerprint"
    );
    let ctx = egui::Context::default();
    let (mut controller, rx) = Controller::new(ctx);
    let password = value["password"]
        .as_str()
        .map(str::to_owned)
        .or_else(|| {
            if value["use_keyring"] == true {
                crate::storage::password(&profile.id)
            } else {
                None
            }
        })
        .context("Probe credentials unavailable")?;
    controller.connect(profile.clone(), password);
    line.clear();
    let exercise = value["exercise"].as_bool().unwrap_or(false);
    let browser_setup = value["browser_setup"] == true;
    let browser_info = value["browser_info"] == true;
    let browser_probe = value["browser_probe"] == true;
    let browser_frame_out = value["browser_frame_out"].as_str().map(str::to_owned);
    let mut browser_frame_seen = false;
    let browser_request = uuid::Uuid::new_v4().to_string();
    let desktop_probe = value["desktop_probe"].as_bool().unwrap_or(false);
    let mut desktop_exercised = false;
    let artifact_probe = value["artifact_probe"].as_str().map(str::to_owned);
    let attachment_probe = value["attachment_probe"].as_str().map(str::to_owned);
    let attachment_cancel = value["attachment_cancel"] == true;
    let mut attachment_cancel_sent = false;
    let mut attachment_upload_id = String::new();
    let artifact_target =
        std::env::temp_dir().join(format!("relay-file-probe-{}.jar", uuid::Uuid::new_v4()));
    let artifact_id = uuid::Uuid::new_v4().to_string();
    let desktop_probe_auto = value["desktop_probe_auto"].as_bool().unwrap_or(false);
    let sid = value["sid"]
        .as_str()
        .map(str::to_owned)
        .unwrap_or_else(|| uuid::Uuid::new_v4().to_string());
    let prompt = value["prompt"]
        .as_str()
        .unwrap_or("Reply with the single word READY. Do not use tools.")
        .to_owned();
    let images = value["images"].as_array().cloned().unwrap_or_default();
    let files = value["files"].as_array().cloned().unwrap_or_default();
    let mode = value["mode"].as_str().unwrap_or("plan").to_owned();
    let mut reply = String::new();
    let mut count = 0;
    let until = std::time::Instant::now() + Duration::from_secs(if browser_setup {660}else{150});
    while std::time::Instant::now() < until {
        match rx.recv_timeout(Duration::from_secs(1)).map(|e| match e {
            Event::Epoch { event, .. } => *event,
            event => event,
        }) {
            Ok(Event::Data { value, .. }) if value["type"] == "hello" => {
                if browser_setup || browser_info || browser_probe {
                    controller.send(&profile.id,json!({"op":if browser_setup{"browser_setup"}else if browser_probe{"browser_probe"}else{"browser_info"},"id":browser_request}));
                    continue;
                }
                controller.send(&profile.id, json!({"op":"sessions"}));
            }
            Ok(Event::Data { value,.. }) if value["type"]=="browser_info" || value["type"]=="browser_setup" => {
                if value["id"]==browser_request && value["running"]!=true {
                    println!("{}",json!({"ok":value["info"]["ready"]==true,"info":value["info"],"message":value["message"]}));
                    controller.disconnect(&profile.id);return Ok(());
                }
            }
            Ok(Event::Data { value,.. }) if value["type"]=="auth_frame" && browser_probe && value["id"]==browser_request => {
                crate::auth_browser::Frame::decode(&value)?;browser_frame_seen=true;
                if let Some(path)=browser_frame_out.as_ref(){
                    use base64::Engine;
                    std::fs::write(path,base64::engine::general_purpose::STANDARD.decode(value["data"].as_str().unwrap_or(""))?)?;
                }
            }
            Ok(Event::Data { value,.. }) if value["type"]=="browser_probe" && browser_probe && value["id"]==browser_request => {
                println!("{}",json!({"ok":value["ok"]==true && browser_frame_seen,"frame_seen":browser_frame_seen,"server":value["server"],"browser_uid":value["browser_uid"],"browser_egress_ip":value["browser_egress_ip"],"result":value["result"],"navigation_history":value["navigation_history"],"tabs":value["tabs"],"native":value["native"]}));
                controller.disconnect(&profile.id);return Ok(());
            }
            Ok(Event::Data { value, .. }) if value["type"] == "sessions" => {
                count = value["sessions"].as_array().map(Vec::len).unwrap_or(0);
                if let Some(path) = attachment_probe.as_ref() {
                    let file = crate::images::from_file(
                        &egui::Context::default(),
                        std::path::Path::new(path),
                    )?;
                    anyhow::ensure!(
                        file.source["type"] == "file",
                        "Attachment probe requires an ordinary file"
                    );
                    controller.send(
                        &profile.id,
                        json!({"op":"_upload_probe","sid":sid,"files":[file.source]}),
                    );
                    continue;
                }
                if let Some(path) = artifact_probe.as_ref() {
                    controller.send(&profile.id,json!({"op":"_artifact_download","id":artifact_id,"path":path,"cwd":"/tmp","target":artifact_target}));
                    continue;
                }
                if !exercise {
                    println!("{}", json!({"ok":true,"sessions":count}));
                    controller.disconnect(&profile.id);
                    return Ok(());
                }
                if desktop_probe {
                    controller.send(
                        &profile.id,
                        json!({"op":"_desktop_workspace","path":std::env::temp_dir()}),
                    );
                }
                if desktop_probe && desktop_probe_auto {
                    controller.send(
                        &profile.id,
                        json!({"op":"_desktop_policy","sid":sid,"auto":true}),
                    );
                }
                controller.send(&profile.id,json!({"op":"prompt","sid":sid,"cwd":"/tmp","mode":mode,"model":"default","text":prompt,"images":images,"files":files,"desktop_enabled":desktop_probe,"desktop_context":{"os":std::env::consts::OS,"workspace":std::env::temp_dir()}}));
            }
            Ok(Event::Data { value: frame, .. }) if frame["type"] == "upload_progress" => {
                if attachment_cancel && !attachment_cancel_sent {
                    attachment_cancel_sent = true;
                    attachment_upload_id = frame["upload_id"].as_str().unwrap_or("").into();
                    controller.send(&profile.id, json!({"op":"stop","sid":sid}));
                }
            }
            Ok(Event::Data { value: frame, .. }) if frame["type"] == "attachment_probe" => {
                let files = frame["files"]
                    .as_array()
                    .context("Missing uploaded files")?;
                anyhow::ensure!(
                    files.len() == 1 && !attachment_cancel,
                    "Unexpected attachment probe result"
                );
                if let Some(expected) = value["expected_sha256"].as_str() {
                    anyhow::ensure!(files[0]["sha256"] == expected, "Upload checksum differs");
                }
                println!(
                    "{}",
                    json!({"ok":true,"sid":sid,"files":files,"paidClaudeTaskStarted":false})
                );
                controller.disconnect(&profile.id);
                return Ok(());
            }
            Ok(Event::Data { value: frame, .. })
                if attachment_cancel_sent && frame["upload_failed"] == true =>
            {
                println!(
                    "{}",
                    json!({"ok":true,"cancelled":true,"sid":sid,"upload_id":attachment_upload_id,"paidClaudeTaskStarted":false})
                );
                controller.disconnect(&profile.id);
                return Ok(());
            }
            Ok(Event::Data { value: frame, .. })
                if frame["type"] == "artifact_status" && frame["id"] == artifact_id =>
            {
                anyhow::ensure!(
                    frame["stage"] != "failed",
                    "{}",
                    frame["message"].as_str().unwrap_or("Download failed")
                );
                if frame["stage"] == "saved" {
                    use sha2::Digest;
                    let bytes = std::fs::read(&artifact_target)?;
                    let hash = format!("{:x}", sha2::Sha256::digest(&bytes));
                    if let Some(expected) = value["expected_sha256"].as_str() {
                        anyhow::ensure!(expected == hash, "Downloaded file checksum differs");
                    }
                    std::fs::remove_file(&artifact_target)?;
                    println!(
                        "{}",
                        json!({"ok":true,"bytes":bytes.len(),"sha256":hash,"pc_control_enabled":false})
                    );
                    controller.disconnect(&profile.id);
                    return Ok(());
                }
            }
            Ok(Event::Data { value: frame, .. }) if frame["type"] == "desktop_completed" => {
                if desktop_probe
                    && frame["result"]["stdout"] == "RELAY_DESKTOP_PROBE"
                    && frame["result"]["exit_code"] == 0
                {
                    desktop_exercised = true;
                }
            }
            Ok(Event::Data { value: frame, .. }) if frame["type"] == "desktop_request" => {
                // Only this fixed harmless probe command can bypass the test UI.
                if desktop_probe
                    && !desktop_probe_auto
                    && frame["tool"] == "run_local_command"
                    && frame["input"]["command"] == "printf RELAY_DESKTOP_PROBE"
                {
                    desktop_exercised = true;
                    controller.approve_desktop(&profile.id, &frame);
                } else {
                    controller.send(&profile.id, json!({"op":"_desktop_deny","id":frame["id"]}));
                }
            }
            Ok(Event::Data { value: frame, .. }) if frame["type"] == "claude" => {
                let data = &frame["data"];
                if data["type"] == "assistant" {
                    if let Some(blocks) = data["message"]["content"].as_array() {
                        for b in blocks {
                            if let Some(text) = b["text"].as_str() {
                                reply.push_str(text);
                            }
                        }
                    }
                }
                if data["type"] == "result" {
                    anyhow::ensure!(
                        !data["is_error"].as_bool().unwrap_or(false),
                        "Claude returned an error: {}",
                        data
                    );
                    anyhow::ensure!(
                        !desktop_probe || desktop_exercised,
                        "Claude did not call the desktop probe tool"
                    );
                    println!(
                        "{}",
                        json!({"ok":true,"sessions":count,"sid":sid,"response":reply,"desktop_exercised":desktop_exercised})
                    );
                    controller.disconnect(&profile.id);
                    return Ok(());
                }
            }
            Ok(Event::Data { value: frame, .. }) if frame["type"] == "permission" => {
                controller.send(
                    &profile.id,
                    json!({"op":"permission","sid":frame["sid"],"id":frame["id"],"allow":false}),
                );
            }
            Ok(Event::Data { value: frame, .. })
                if frame["type"] == "error" || frame["type"] == "fatal" =>
            {
                anyhow::bail!("{}", frame["message"])
            }
            Ok(Event::Data { value: frame, .. }) if frame["type"] == "run_closed" => {
                anyhow::bail!("Claude closed: {}", frame["detail"])
            }
            Ok(Event::Error { message, .. }) => anyhow::bail!(message),
            _ => {}
        }
    }
    anyhow::bail!("Transport probe timed out")
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn quotes_all_shell_metacharacters() {
        assert_eq!(shell_quote("hello'\n$(echo x)"), "'hello'\\''\n$(echo x)'");
    }
}
