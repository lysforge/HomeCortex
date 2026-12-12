// Copyright (c) 2026 HomeCortex Contributors
// Adapted from stevenjoezhang/xiaoai-agent (https://github.com/stevenjoezhang/xiaoai-agent)
// Licensed under the GNU Lesser General Public License v3.0 (LGPL-3.0).
// See devices/oh2p/LICENSE-LGPL-3.0 and THIRD_PARTY.md for full attribution.
//
// Modifications for HomeCortex:
// - Added STREAM_WAKEUP / STREAM_WAKEUP_END PCM forwarding for wake-word 3D-Speaker voiceprint
// - Made stop_capture / finish_dialog idempotent for multi-stage speech -> music transitions

use std::fmt::Write as _;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use tokio::net::UnixDatagram;
use tokio::sync::mpsc::error::TrySendError;
use tokio::sync::{mpsc, oneshot};
use tokio::task::JoinHandle;

pub const DEFAULT_SOCKET_PATH: &str = "/tmp/mico_aivs_lab/usock/speech.usock";
const NATIVE_FULL_DUPLEX_PATH: &str = "/data/mipns/dialog_continuous";
const DISABLED_FULL_DUPLEX_PATH: &str = "/data/mipns/dialog_continuous.homecortex-disabled";
const MAX_DATAGRAM_SIZE: usize = 256 * 1024;
const AUDIO_QUEUE_CAPACITY: usize = 512;

const SPEECH_TYPE_UPWARD: u64 = 0;
const SPEECH_TYPE_DOWNWARD: u64 = 1;

const UP_REGISTER: u64 = 0;
const UP_STREAM_PREPARE: u64 = 1;
const UP_STREAM_CANCEL: u64 = 2;
const UP_STREAM_TRANSMITTING: u64 = 3;
const UP_STREAM_END: u64 = 4;

const DOWN_REGISTER_RESPONSE: u64 = 0;
const DOWN_STREAM_PREPARE_RESPONSE: u64 = 1;
const DOWN_STOP_CAPTURE: u64 = 2;
const DOWN_EXPECT_SPEECH: u64 = 3;
const DOWN_DIALOG_FINISH: u64 = 5;
const DOWN_ENABLE_VOICE_WAKEUP: u64 = 9;

const STREAM_WAKEUP: u64 = 0;
const STREAM_WAKEUP_END: u64 = 1;
const STREAM_ASR: u64 = 2;

const ACTIVATE_WAKEUP: u64 = 0;

pub type DynResult<T> = Result<T, Box<dyn std::error::Error + Send + Sync>>;

pub enum SpeechServiceEvent {
    Registered {
        vendor: String,
        codec: Option<String>,
    },
    Turn(SpeechTurn),
    Fatal(String),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ActivationMode {
    Wakeup,
    FollowUp,
    Unknown(u64),
}

impl ActivationMode {
    fn from_wire(value: u64) -> Self {
        match value {
            ACTIVATE_WAKEUP => Self::Wakeup,
            1 => Self::FollowUp,
            other => Self::Unknown(other),
        }
    }

    pub fn is_wakeup(self) -> bool {
        self == Self::Wakeup
    }
}

#[derive(Debug)]
pub enum SpeechInput {
    WakeupPcm(Vec<u8>),
    WakeupEnd,
    Pcm(Vec<u8>),
    End,
    Cancelled,
}

pub struct SpeechTurn {
    id: u64,
    activation: ActivationMode,
    interaction_mode: u64,
    input_rx: mpsc::Receiver<SpeechInput>,
    handle: SpeechHandle,
    stop_requested: bool,
}

impl SpeechTurn {
    pub fn id(&self) -> u64 {
        self.id
    }

    pub fn activation(&self) -> ActivationMode {
        self.activation
    }

    pub fn interaction_mode(&self) -> u64 {
        self.interaction_mode
    }

    pub async fn recv(&mut self) -> Option<SpeechInput> {
        self.input_rx.recv().await
    }

    pub async fn stop_capture(&mut self) -> DynResult<()> {
        if self.stop_requested {
            return Ok(());
        }
        self.stop_requested = true;
        self.handle.stop_capture(self.id).await
    }
}

pub struct SpeechService {
    handle: SpeechHandle,
    event_rx: mpsc::Receiver<SpeechServiceEvent>,
    task: JoinHandle<()>,
    socket_path: PathBuf,
}

impl SpeechService {
    pub async fn bind(socket_path: impl Into<PathBuf>) -> DynResult<Self> {
        let socket_path = socket_path.into();
        ensure_native_speech_server_stopped(&socket_path)?;
        disable_native_full_duplex(&socket_path)?;
        prepare_socket_path(&socket_path)?;
        let socket = UnixDatagram::bind(&socket_path)?;

        let (event_tx, event_rx) = mpsc::channel(16);
        let (command_tx, command_rx) = mpsc::channel(32);
        let handle = SpeechHandle { command_tx };
        let task_handle = handle.clone();
        let task_event_tx = event_tx.clone();
        let task = tokio::spawn(async move {
            if let Err(err) = run_service(socket, event_tx, command_rx, task_handle).await {
                let _ = task_event_tx
                    .send(SpeechServiceEvent::Fatal(format!("{err}")))
                    .await;
            }
        });

        eprintln!("[speech] listening on {}", socket_path.display());
        Ok(Self {
            handle,
            event_rx,
            task,
            socket_path,
        })
    }

    pub fn handle(&self) -> SpeechHandle {
        self.handle.clone()
    }

    pub async fn recv(&mut self) -> Option<SpeechServiceEvent> {
        self.event_rx.recv().await
    }
}

impl Drop for SpeechService {
    fn drop(&mut self) {
        self.task.abort();
        let _ = fs::remove_file(&self.socket_path);
    }
}

#[derive(Clone)]
pub struct SpeechHandle {
    command_tx: mpsc::Sender<ServiceCommand>,
}

impl SpeechHandle {
    pub async fn stop_capture(&self, turn_id: u64) -> DynResult<()> {
        self.send(turn_id, CommandKind::StopCapture).await
    }

    pub async fn continue_dialog(&self, turn_id: u64) -> DynResult<()> {
        self.send(
            turn_id,
            CommandKind::Finish {
                continue_dialog: true,
            },
        )
        .await
    }

    pub async fn finish_dialog(&self, turn_id: u64) -> DynResult<()> {
        self.send(
            turn_id,
            CommandKind::Finish {
                continue_dialog: false,
            },
        )
        .await
    }

    async fn send(&self, turn_id: u64, kind: CommandKind) -> DynResult<()> {
        let (result_tx, result_rx) = oneshot::channel();
        self.command_tx
            .send(ServiceCommand {
                turn_id,
                kind,
                result_tx,
            })
            .await
            .map_err(|_| "speech.usock service stopped")?;
        result_rx
            .await
            .map_err(|_| "speech.usock command response dropped")?
    }
}

struct ServiceCommand {
    turn_id: u64,
    kind: CommandKind,
    result_tx: oneshot::Sender<DynResult<()>>,
}

enum CommandKind {
    StopCapture,
    Finish { continue_dialog: bool },
}

struct ActiveStream {
    id: u64,
    input_tx: mpsc::Sender<SpeechInput>,
}

#[derive(Default)]
struct ServiceState {
    peer: Option<PathBuf>,
    current: Option<ActiveStream>,
    last_turn_id: Option<u64>,
    finished_turn_id: Option<u64>,
    dialog_id: Option<String>,
    next_turn_id: u64,
    chat_count: u64,
    dialog_count: u64,
}

async fn run_service(
    socket: UnixDatagram,
    event_tx: mpsc::Sender<SpeechServiceEvent>,
    mut command_rx: mpsc::Receiver<ServiceCommand>,
    handle: SpeechHandle,
) -> DynResult<()> {
    let mut state = ServiceState::default();
    let mut buffer = vec![0_u8; MAX_DATAGRAM_SIZE];

    loop {
        tokio::select! {
            packet = socket.recv_from(&mut buffer) => {
                let (size, peer) = match packet {
                    Ok(v) => v,
                    Err(err) => {
                        eprintln!("[speech] recv_from error (continuing): {err}");
                        tokio::time::sleep(std::time::Duration::from_millis(50)).await;
                        continue;
                    }
                };
                let Some(peer_path) = peer.as_pathname().map(Path::to_path_buf) else {
                    continue;
                };
                match decode_speech_upward(&buffer[..size]) {
                    Ok(Some(event)) => {
                        if let Err(err) = handle_upward(&socket, &peer_path, &event_tx, &handle, &mut state, event).await {
                            eprintln!("[speech] handle_upward transient error (continuing): {err}");
                        }
                    }
                    Ok(None) => {}
                    Err(err) => eprintln!("[speech] malformed datagram ({size}B): {err}"),
                }
            }
            command = command_rx.recv() => {
                let Some(command) = command else {
                    return Ok(());
                };
                let result = handle_command(&socket, &mut state, command.turn_id, command.kind).await;
                let _ = command.result_tx.send(result);
            }
        }
    }
}

async fn handle_upward(
    socket: &UnixDatagram,
    peer: &Path,
    event_tx: &mpsc::Sender<SpeechServiceEvent>,
    handle: &SpeechHandle,
    state: &mut ServiceState,
    event: UpEvent,
) -> DynResult<()> {
    if event.up_type != UP_REGISTER && state.peer.as_deref() != Some(peer) {
        return Ok(());
    }
    match event.up_type {
        UP_REGISTER => {
            let vendor = event.speech_vendor.unwrap_or_else(|| "unknown".to_string());
            let codec = event.speech_codec.filter(|v| !v.trim().is_empty());
            if codec.as_deref().is_some_and(|v| {
                !matches!(v.to_ascii_lowercase().as_str(), "pcm" | "pcm16" | "s16le")
            }) {
                let codec_name = codec.as_deref().unwrap_or_default();
                let _ = event_tx
                    .send(SpeechServiceEvent::Fatal(format!(
                        "unsupported mipns codec {codec_name:?}; remove -r opus32 from /etc/init.d/pns"
                    )))
                    .await;
                return Ok(());
            }
            if let Some(stream) = state.current.take() {
                let _ = stream.input_tx.try_send(SpeechInput::Cancelled);
            }
            state.peer = Some(peer.to_path_buf());
            state.last_turn_id = None;
            state.finished_turn_id = None;
            state.dialog_id = None;
            state.chat_count = 0;
            send_downward(socket, peer, DOWN_REGISTER_RESPONSE, None, None).await?;
            send_downward(socket, peer, DOWN_ENABLE_VOICE_WAKEUP, None, None).await?;
            eprintln!(
                "[speech] mipns registered vendor={vendor} codec={}",
                codec.as_deref().unwrap_or("pcm16")
            );
            let _ = event_tx
                .send(SpeechServiceEvent::Registered { vendor, codec })
                .await;
        }
        UP_STREAM_PREPARE => {
            if let Some(previous) = state.current.take() {
                let _ = previous.input_tx.try_send(SpeechInput::Cancelled);
            }
            let activate_mode = event.activate_mode.unwrap_or_default();
            let interaction_mode = event.interact_mode.unwrap_or_default();
            let activation = ActivationMode::from_wire(activate_mode);
            if activation.is_wakeup() {
                state.dialog_count = state.dialog_count.saturating_add(1);
                state.chat_count = 1;
            } else {
                state.chat_count = state.chat_count.saturating_add(1).max(1);
            }
            state.next_turn_id = state.next_turn_id.saturating_add(1);
            let id = state.next_turn_id;
            let dialog_id = make_dialog_id(id);
            let (input_tx, input_rx) = mpsc::channel(AUDIO_QUEUE_CAPACITY);
            state.current = Some(ActiveStream { id, input_tx });
            state.last_turn_id = Some(id);
            state.finished_turn_id = None;
            state.dialog_id = Some(dialog_id.clone());

            let response = message([bool_field(1, true)]);
            send_downward(
                socket,
                peer,
                DOWN_STREAM_PREPARE_RESPONSE,
                Some(&dialog_id),
                Some((3, response)),
            )
            .await?;
            eprintln!("[speech] stream prepared id={id} activation={activation:?} mode={interaction_mode}");
            let _ = event_tx
                .send(SpeechServiceEvent::Turn(SpeechTurn {
                    id,
                    activation,
                    interaction_mode,
                    input_rx,
                    handle: handle.clone(),
                    stop_requested: false,
                }))
                .await;
        }
        UP_STREAM_CANCEL => {
            if let Some(stream) = state.current.take() {
                eprintln!("[speech] stream cancelled id={}", stream.id);
                let _ = stream.input_tx.try_send(SpeechInput::Cancelled);
            }
        }
        UP_STREAM_TRANSMITTING => {
            if let Some(stream) = &state.current {
                match event.transmit_type {
                    Some(STREAM_ASR) => {
                        match stream.input_tx.try_send(SpeechInput::Pcm(event.data)) {
                            Ok(()) | Err(TrySendError::Closed(_)) => {}
                            Err(TrySendError::Full(_)) => {
                                eprintln!("[speech] audio queue full on turn {}, dropping chunk", stream.id);
                            }
                        }
                    }
                    Some(STREAM_WAKEUP) => {
                        if !event.data.is_empty() {
                            let _ = stream.input_tx.try_send(SpeechInput::WakeupPcm(event.data));
                        }
                    }
                    Some(STREAM_WAKEUP_END) => {
                        if !event.data.is_empty() {
                            let _ = stream.input_tx.try_send(SpeechInput::WakeupPcm(event.data));
                        }
                        let _ = stream.input_tx.try_send(SpeechInput::WakeupEnd);
                    }
                    _ => {}
                }
            }
        }
        UP_STREAM_END => {
            if let Some(stream) = state.current.take() {
                eprintln!("[speech] stream ended id={}", stream.id);
                let _ = stream.input_tx.try_send(SpeechInput::End);
            }
        }
        _ => {}
    }
    Ok(())
}

async fn handle_command(
    socket: &UnixDatagram,
    state: &mut ServiceState,
    turn_id: u64,
    kind: CommandKind,
) -> DynResult<()> {
    let Some(peer) = state.peer.as_deref() else {
        return Ok(());
    };
    if state.last_turn_id != Some(turn_id) {
        return Ok(());
    }

    match kind {
        CommandKind::StopCapture => {
            send_downward(
                socket,
                peer,
                DOWN_STOP_CAPTURE,
                state.dialog_id.as_deref(),
                None,
            )
            .await?;
        }
        CommandKind::Finish { continue_dialog } => {
            if state.finished_turn_id == Some(turn_id) {
                return Ok(());
            }
            state.finished_turn_id = Some(turn_id);
            if continue_dialog {
                let expect = message([bool_field(2, false)]);
                send_downward(
                    socket,
                    peer,
                    DOWN_EXPECT_SPEECH,
                    state.dialog_id.as_deref(),
                    Some((4, expect)),
                )
                .await?;
            }
            let finish = message([
                bool_field(1, false),
                bool_field(2, continue_dialog),
                bool_field(3, continue_dialog),
                bool_field(4, !continue_dialog),
                varint_field(5, state.chat_count),
                varint_field(6, state.dialog_count),
            ]);
            send_downward(
                socket,
                peer,
                DOWN_DIALOG_FINISH,
                state.dialog_id.as_deref(),
                Some((6, finish)),
            )
            .await?;
        }
    }
    Ok(())
}

async fn send_downward(
    socket: &UnixDatagram,
    peer: &Path,
    down_type: u64,
    dialog_id: Option<&str>,
    body: Option<(u64, Vec<u8>)>,
) -> DynResult<()> {
    let mut downward = vec![varint_field(1, down_type)];
    if let Some(dialog_id) = dialog_id {
        downward.push(bytes_field(2, dialog_id.as_bytes()));
    }
    if let Some((field, value)) = body {
        downward.push(bytes_field(field, &value));
    }
    let speech = message([
        varint_field(1, SPEECH_TYPE_DOWNWARD),
        bytes_field(3, &message(downward)),
    ]);
    let written = socket.send_to(&speech, peer).await?;
    if written != speech.len() {
        return Err(format!("short datagram write {written}/{}", speech.len()).into());
    }
    Ok(())
}

fn make_dialog_id(seq: u64) -> String {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let mut id = String::with_capacity(32);
    let _ = write!(
        &mut id,
        "{:016x}{:016x}",
        (nanos as u64) ^ 0x9e37_79b9_7f4a_7c15,
        seq.wrapping_mul(0xbf58_476d_1ce4_e5b9)
    );
    id
}

fn disable_native_full_duplex(socket_path: &Path) -> DynResult<()> {
    if socket_path != Path::new(DEFAULT_SOCKET_PATH) || !Path::new("/proc").is_dir() {
        return Ok(());
    }
    let active = Path::new(NATIVE_FULL_DUPLEX_PATH);
    if !active.exists() {
        return Ok(());
    }
    let disabled = Path::new(DISABLED_FULL_DUPLEX_PATH);
    if disabled.exists() {
        fs::remove_file(active)?;
    } else {
        fs::rename(active, disabled)?;
    }
    eprintln!("[speech] disabled native /data/mipns/dialog_continuous");
    Ok(())
}

fn ensure_native_speech_server_stopped(socket_path: &Path) -> DynResult<()> {
    if socket_path != Path::new(DEFAULT_SOCKET_PATH) || !Path::new("/proc").is_dir() {
        return Ok(());
    }
    for entry in fs::read_dir("/proc")? {
        let entry = entry?;
        if entry.file_name().to_string_lossy().parse::<u32>().is_err() {
            continue;
        }
        let Ok(cmdline) = fs::read(entry.path().join("cmdline")) else {
            continue;
        };
        let exe = cmdline.split(|b| *b == 0).next().unwrap_or_default();
        if Path::new(String::from_utf8_lossy(exe).as_ref())
            .file_name()
            .is_some_and(|n| n == "mico_aivs_lab")
        {
            return Err("mico_aivs_lab must be stopped before binding speech.usock; use start-agent.sh".into());
        }
    }
    Ok(())
}

fn prepare_socket_path(path: &Path) -> DynResult<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    if path.exists() {
        fs::remove_file(path)?;
    }
    Ok(())
}

#[derive(Debug, Default)]
struct UpEvent {
    up_type: u64,
    speech_vendor: Option<String>,
    speech_codec: Option<String>,
    activate_mode: Option<u64>,
    interact_mode: Option<u64>,
    transmit_type: Option<u64>,
    data: Vec<u8>,
}

fn decode_speech_upward(buf: &[u8]) -> DynResult<Option<UpEvent>> {
    let fields = parse_fields(buf)?;
    if find_varint(&fields, 1) != Some(SPEECH_TYPE_UPWARD) {
        return Ok(None);
    }
    let upward = find_bytes(&fields, 2).ok_or("upward message has no body")?;
    let fields = parse_fields(upward)?;
    let up_type = find_varint(&fields, 1).ok_or("upward body has no type")?;
    let mut event = UpEvent {
        up_type,
        ..UpEvent::default()
    };
    match up_type {
        UP_REGISTER => {
            if let Some(body) = find_bytes(&fields, 2) {
                let body = parse_fields(body)?;
                event.speech_vendor = find_string(&body, 1);
                event.speech_codec = find_string(&body, 2);
            }
        }
        UP_STREAM_PREPARE => {
            if let Some(body) = find_bytes(&fields, 3) {
                let body = parse_fields(body)?;
                event.activate_mode = find_varint(&body, 1);
                event.interact_mode = find_varint(&body, 2);
            }
        }
        UP_STREAM_TRANSMITTING => {
            if let Some(body) = find_bytes(&fields, 4) {
                let body = parse_fields(body)?;
                event.transmit_type = find_varint(&body, 1);
                event.data = find_bytes(&body, 2).unwrap_or_default().to_vec();
            }
        }
        _ => {}
    }
    Ok(Some(event))
}

fn find_varint(fields: &[Field], number: u64) -> Option<u64> {
    fields.iter().find_map(|f| match f {
        Field::Varint { number: n, value } if *n == number => Some(*value),
        _ => None,
    })
}

fn find_bytes(fields: &[Field], number: u64) -> Option<&[u8]> {
    fields.iter().find_map(|f| match f {
        Field::Bytes { number: n, value } if *n == number => Some(value.as_slice()),
        _ => None,
    })
}

fn find_string(fields: &[Field], number: u64) -> Option<String> {
    String::from_utf8(find_bytes(fields, number)?.to_vec()).ok()
}

fn message(parts: impl IntoIterator<Item = Vec<u8>>) -> Vec<u8> {
    parts.into_iter().flatten().collect()
}

fn varint_field(number: u64, value: u64) -> Vec<u8> {
    let mut out = Vec::new();
    encode_varint(number << 3, &mut out);
    encode_varint(value, &mut out);
    out
}

fn bool_field(number: u64, value: bool) -> Vec<u8> {
    varint_field(number, u64::from(value))
}

fn bytes_field(number: u64, value: &[u8]) -> Vec<u8> {
    let mut out = Vec::new();
    encode_varint((number << 3) | 2, &mut out);
    encode_varint(value.len() as u64, &mut out);
    out.extend_from_slice(value);
    out
}

fn encode_varint(mut value: u64, out: &mut Vec<u8>) {
    while value >= 0x80 {
        out.push((value as u8) | 0x80);
        value >>= 7;
    }
    out.push(value as u8);
}

enum Field {
    Varint { number: u64, value: u64 },
    Bytes { number: u64, value: Vec<u8> },
}

fn parse_fields(mut buf: &[u8]) -> DynResult<Vec<Field>> {
    let mut fields = Vec::new();
    while !buf.is_empty() {
        let key = decode_varint(&mut buf)?;
        let number = key >> 3;
        if number == 0 {
            return Err("invalid protobuf field 0".into());
        }
        match key & 7 {
            0 => fields.push(Field::Varint {
                number,
                value: decode_varint(&mut buf)?,
            }),
            1 => {
                if buf.len() < 8 {
                    return Err("truncated fixed64".into());
                }
                buf = &buf[8..];
            }
            2 => {
                let len = usize::try_from(decode_varint(&mut buf)?)?;
                if buf.len() < len {
                    return Err("truncated bytes".into());
                }
                fields.push(Field::Bytes {
                    number,
                    value: buf[..len].to_vec(),
                });
                buf = &buf[len..];
            }
            5 => {
                if buf.len() < 4 {
                    return Err("truncated fixed32".into());
                }
                buf = &buf[4..];
            }
            wire => return Err(format!("unsupported wire type {wire}").into()),
        }
    }
    Ok(fields)
}

fn decode_varint(buf: &mut &[u8]) -> DynResult<u64> {
    let mut value = 0_u64;
    for shift in (0..64).step_by(7) {
        let Some((&byte, rest)) = buf.split_first() else {
            return Err("truncated varint".into());
        };
        *buf = rest;
        value |= u64::from(byte & 0x7f) << shift;
        if byte & 0x80 == 0 {
            return Ok(value);
        }
    }
    Err("varint too long".into())
}
