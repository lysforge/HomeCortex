mod audio;
mod speech;

use std::env;
use std::time::Duration;

use futures_util::{SinkExt, StreamExt};
use serde_json::{json, Value};
use tokio::sync::mpsc;
use tokio::time::{interval, sleep, timeout, Instant};
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::http::HeaderValue;
use tokio_tungstenite::tungstenite::Message;

use crate::audio::{
    blink_ready, handle_volume_cmd, led_cleanup, led_show, led_shut, request_followup_capture,
    rms_s16le, AudioPlayer, DrainingPlayer, LED_LISTENING, LED_SPEAKING, LED_THINKING,
    LED_USER_SPEAKING,
};
use crate::speech::{SpeechHandle, SpeechInput, SpeechService, SpeechServiceEvent, SpeechTurn, DEFAULT_SOCKET_PATH};

const MAX_WAKEUP_PCM_BYTES: usize = 16000 * 2 * 3; // 3s cap

enum CloudEvent {
    Connected,
    Disconnected,
    Text(Value),
    Audio(Vec<u8>),
}

enum DrainAction {
    ContinueDialog(u64),
    FinishDialog(u64),
    None,
}

struct PendingAudioStart {
    kind: String,
    sample_rate: u32,
    title: String,
    deadline: Instant,
    buffered: Vec<Vec<u8>>,
}

enum CapturePhase {
    SchemeAWindow {
        deadline: Option<Instant>,
        outer_deadline: Instant,
        bytes_seen: usize,
        speech_chunks: usize,
        max_rms: f32,
        buffered: Vec<Vec<u8>>,
        wakeup_pcm: Vec<u8>,
    },
    Streaming {
        speech_detected: bool,
        cloud_speech_started: bool,
        last_speech_at: Option<Instant>,
        idle_deadline: Instant,
        sent_bytes: usize,
    },
}

struct ActiveTurn {
    turn: SpeechTurn,
    phase: CapturePhase,
}

fn env_u64(key: &str, default: u64) -> u64 {
    env::var(key).ok().and_then(|v| v.parse().ok()).unwrap_or(default)
}

fn env_f32(key: &str, default: f32) -> f32 {
    env::var(key).ok().and_then(|v| v.parse().ok()).unwrap_or(default)
}

fn b64_encode(input: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(((input.len() + 2) / 3) * 4);
    let mut chunks = input.chunks_exact(3);
    for c in chunks.by_ref() {
        let n = ((c[0] as u32) << 16) | ((c[1] as u32) << 8) | (c[2] as u32);
        out.push(TABLE[((n >> 18) & 63) as usize] as char);
        out.push(TABLE[((n >> 12) & 63) as usize] as char);
        out.push(TABLE[((n >> 6) & 63) as usize] as char);
        out.push(TABLE[(n & 63) as usize] as char);
    }
    let rem = chunks.remainder();
    if rem.len() == 1 {
        let n = (rem[0] as u32) << 16;
        out.push(TABLE[((n >> 18) & 63) as usize] as char);
        out.push(TABLE[((n >> 12) & 63) as usize] as char);
        out.push('=');
        out.push('=');
    } else if rem.len() == 2 {
        let n = ((rem[0] as u32) << 16) | ((rem[1] as u32) << 8);
        out.push(TABLE[((n >> 18) & 63) as usize] as char);
        out.push(TABLE[((n >> 12) & 63) as usize] as char);
        out.push(TABLE[((n >> 6) & 63) as usize] as char);
        out.push('=');
    }
    out
}

async fn ws_connection_loop(
    server_url: String,
    device_id: String,
    mut outbound_rx: mpsc::Receiver<Message>,
    inbound_tx: mpsc::Sender<CloudEvent>,
) {
    let mut backoff_secs = 1u64;
    loop {
        eprintln!("[ws] connecting to realtime gateway ...");
        let req_res = server_url.as_str().into_client_request();
        let mut req = match req_res {
            Ok(r) => r,
            Err(e) => {
                eprintln!("[ws] invalid URL: {e}");
                sleep(Duration::from_secs(5)).await;
                continue;
            }
        };
        if let Ok(hv) = HeaderValue::from_str(&device_id) {
            req.headers_mut().insert("Device-Id", hv);
        }

        match timeout(Duration::from_secs(10), tokio_tungstenite::connect_async(req)).await {
            Ok(Ok((ws_stream, _))) => {
                eprintln!("[ws] connected!");
                backoff_secs = 1;
                let _ = inbound_tx.send(CloudEvent::Connected).await;

                let (mut sink, mut stream) = ws_stream.split();
                let hello = json!({
                    "type": "hello",
                    "device_id": device_id,
                    "sample_rate_in": 16000,
                    "sample_rate_out": 24000,
                });
                match timeout(
                    Duration::from_secs(8),
                    sink.send(Message::Text(hello.to_string().into())),
                )
                .await
                {
                    Ok(Ok(())) => {}
                    Ok(Err(e)) => {
                        eprintln!("[ws] hello send failed: {e}");
                        let _ = inbound_tx.send(CloudEvent::Disconnected).await;
                        continue;
                    }
                    Err(_) => {
                        eprintln!("[ws] hello send timed out");
                        let _ = inbound_tx.send(CloudEvent::Disconnected).await;
                        continue;
                    }
                }

                while outbound_rx.try_recv().is_ok() {}

                let mut ping_tick = interval(Duration::from_secs(20));
                ping_tick.tick().await;
                let mut last_rx = Instant::now();

                loop {
                    tokio::select! {
                        out = outbound_rx.recv() => {
                            let Some(msg) = out else { return; };
                            match timeout(Duration::from_secs(8), sink.send(msg)).await {
                                Ok(Ok(())) => {}
                                Ok(Err(e)) => {
                                    eprintln!("[ws] send error: {e}");
                                    break;
                                }
                                Err(_) => {
                                    eprintln!("[ws] send timed out (8s)");
                                    break;
                                }
                            }
                        }
                        inc = stream.next() => {
                            match inc {
                                Some(Ok(Message::Text(txt))) => {
                                    last_rx = Instant::now();
                                    if let Ok(val) = serde_json::from_str::<Value>(&txt) {
                                        if inbound_tx.send(CloudEvent::Text(val)).await.is_err() {
                                            return;
                                        }
                                    }
                                }
                                Some(Ok(Message::Binary(bin))) => {
                                    last_rx = Instant::now();
                                    if inbound_tx.send(CloudEvent::Audio(bin.to_vec())).await.is_err() {
                                        return;
                                    }
                                }
                                Some(Ok(Message::Ping(p))) => {
                                    last_rx = Instant::now();
                                    let _ = timeout(Duration::from_secs(5), sink.send(Message::Pong(p))).await;
                                }
                                Some(Ok(Message::Pong(_))) => {
                                    last_rx = Instant::now();
                                }
                                Some(Ok(Message::Close(f))) => {
                                    eprintln!("[ws] closed by server: {f:?}");
                                    break;
                                }
                                Some(Err(e)) => {
                                    eprintln!("[ws] read error: {e}");
                                    break;
                                }
                                None => {
                                    eprintln!("[ws] stream ended");
                                    break;
                                }
                                _ => {}
                            }
                        }
                        _ = ping_tick.tick() => {
                            if last_rx.elapsed() > Duration::from_secs(45) {
                                eprintln!(
                                    "[ws] pong/rx timeout ({:.0}s silent), reconnecting",
                                    last_rx.elapsed().as_secs_f32()
                                );
                                break;
                            }
                            match timeout(Duration::from_secs(8), sink.send(Message::Ping(Vec::new().into()))).await {
                                Ok(Ok(())) => {}
                                Ok(Err(e)) => {
                                    eprintln!("[ws] ping error: {e}");
                                    break;
                                }
                                Err(_) => {
                                    eprintln!("[ws] ping send timed out");
                                    break;
                                }
                            }
                        }
                    }
                }
                let _ = inbound_tx.send(CloudEvent::Disconnected).await;
            }
            Ok(Err(e)) => {
                eprintln!("[ws] connect error: {e}");
            }
            Err(_) => {
                eprintln!("[ws] connect timed out (10s)");
            }
        }
        sleep(Duration::from_secs(backoff_secs)).await;
        backoff_secs = (backoff_secs * 2).min(5);
    }
}

fn send_json(tx: &mpsc::Sender<Message>, val: Value) {
    let _ = tx.try_send(Message::Text(val.to_string().into()));
}

async fn begin_audio_playback(
    player: &mut AudioPlayer,
    speech_handle: &SpeechHandle,
    current_turn_id: u64,
    current_audio_kind: &mut String,
    kind: &str,
    sr: u32,
    title: &str,
    buffered: Vec<Vec<u8>>,
) {
    *current_audio_kind = kind.to_string();
    if kind == "music" {
        let _ = speech_handle.finish_dialog(current_turn_id).await;
        led_cleanup().await;
        eprintln!("[main] starting music playback ({sr}Hz): {title}");
    } else {
        led_shut(LED_THINKING).await;
        led_shut(LED_LISTENING).await;
        led_show(LED_SPEAKING).await;
    }
    player.start(sr).await;
    for pcm in buffered {
        player.write(pcm);
    }
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
    let _ = rustls::crypto::ring::default_provider().install_default();

    let server_url = env::var("REALTIME_WS_URL")
        .or_else(|_| env::args().nth(1).ok_or(()))
        .expect("Set REALTIME_WS_URL or pass wss://... URL as argv[1]");
    let device_id = env::var("DEVICE_ID").unwrap_or_else(|_| "02:00:00:00:00:01".to_string());
    let socket_path = env::var("SPEECH_SOCKET").unwrap_or_else(|_| DEFAULT_SOCKET_PATH.to_string());
    let scheme_a_ms = env_u64("SCHEME_A_WINDOW_MS", 480);
    let speech_rms_threshold = env_f32("SPEECH_RMS_THRESHOLD", 550.0);
    let followup_idle_secs = env_u64("FOLLOWUP_IDLE_SECS", 12);

    eprintln!(
        "[main] starting homecortex-oh2p device_id={device_id} scheme_a_ms={scheme_a_ms} rms_thresh={speech_rms_threshold} idle_s={followup_idle_secs}"
    );

    let mut speech = SpeechService::bind(&socket_path).await?;
    let speech_handle = speech.handle();

    let (outbound_tx, outbound_rx) = mpsc::channel::<Message>(512);
    let (inbound_tx, mut inbound_rx) = mpsc::channel::<CloudEvent>(512);

    tokio::spawn(ws_connection_loop(
        server_url,
        device_id,
        outbound_rx,
        inbound_tx,
    ));

    let mut player = AudioPlayer::new();
    let mut draining: Option<(DrainingPlayer, DrainAction)> = None;
    let mut pending_audio: Option<PendingAudioStart> = None;
    let mut active_turn: Option<ActiveTurn> = None;
    let mut awaiting_followup: Option<(u64, Instant)> = None;
    let mut awaiting_reply = false;
    let mut current_turn_id: u64 = 0;
    let mut current_audio_kind = String::new();
    let mut ws_connected = false;

    let mut tick = interval(Duration::from_millis(50));
    led_cleanup().await;

    loop {
        tokio::select! {
            biased;
            // 1. Hardware mipns-xiaomi speech events (HIGHEST PRIORITY: wakeup barge-in!)
            ev = speech.recv() => {
                let Some(ev) = ev else {
                    eprintln!("[main] speech.usock service terminated");
                    break;
                };
                match ev {
                    SpeechServiceEvent::Registered { vendor, codec } => {
                        eprintln!("[main] hardware frontend ready: vendor={vendor} codec={}", codec.as_deref().unwrap_or("pcm16"));
                        blink_ready().await;
                    }
                    SpeechServiceEvent::Fatal(msg) => {
                        eprintln!("[main] FATAL speech error: {msg}");
                        return Err(msg.into());
                    }
                    SpeechServiceEvent::Turn(turn) if turn.activation().is_wakeup() => {
                        let tid = turn.id();
                        eprintln!("[main] WAKEUP turn={tid} mode={}", turn.interaction_mode());

                        let was_busy = player.is_active()
                            || draining.is_some()
                            || pending_audio.is_some()
                            || active_turn.is_some()
                            || awaiting_reply
                            || awaiting_followup.is_some();
                        pending_audio = None;
                        player.abort_now().await;
                        if let Some((dp, _)) = draining.take() {
                            dp.abort_now().await;
                        }
                        if let Some(mut old) = active_turn.take() {
                            let _ = old.turn.stop_capture().await;
                        }
                        awaiting_followup = None;
                        awaiting_reply = false;
                        current_audio_kind.clear();

                        if was_busy && ws_connected {
                            send_json(&outbound_tx, json!({"type": "abort", "reason": "wakeup"}));
                        }

                        current_turn_id = tid;
                        led_cleanup().await;
                        led_show(LED_LISTENING).await;

                        if !ws_connected {
                            eprintln!("[main] WS not connected yet; finishing turn={tid}");
                            let mut t = turn;
                            let _ = t.stop_capture().await;
                            let _ = speech_handle.finish_dialog(tid).await;
                            led_cleanup().await;
                            continue;
                        }

                        active_turn = Some(ActiveTurn {
                            turn,
                            phase: CapturePhase::SchemeAWindow {
                                deadline: None,
                                outer_deadline: Instant::now() + Duration::from_millis(scheme_a_ms + 1800),
                                bytes_seen: 0,
                                speech_chunks: 0,
                                max_rms: 0.0,
                                buffered: Vec::new(),
                                wakeup_pcm: Vec::with_capacity(48_000),
                            },
                        });
                    }
                    SpeechServiceEvent::Turn(mut turn) => {
                        let tid = turn.id();
                        if awaiting_followup.is_some() && ws_connected {
                            eprintln!("[main] FOLLOWUP turn={tid} accepted");
                            awaiting_followup = None;
                            current_turn_id = tid;
                            led_show(LED_LISTENING).await;
                            send_json(&outbound_tx, json!({
                                "type": "turn_start",
                                "turn_id": tid,
                                "activation": "followup",
                            }));
                            active_turn = Some(ActiveTurn {
                                turn,
                                phase: CapturePhase::Streaming {
                                    speech_detected: false,
                                    cloud_speech_started: false,
                                    last_speech_at: None,
                                    idle_deadline: Instant::now() + Duration::from_secs(followup_idle_secs),
                                    sent_bytes: 0,
                                },
                            });
                        } else {
                            eprintln!("[main] rejecting orphaned non-wakeup turn={tid}");
                            let _ = turn.stop_capture().await;
                            let _ = speech_handle.finish_dialog(tid).await;
                        }
                    }
                }
            }

            // 2. Incoming PCM & WakeupPcm frames from active mipns capture turn
            pcm_ev = async {
                match active_turn.as_mut() {
                    Some(at) => at.turn.recv().await,
                    None => std::future::pending().await,
                }
            } => {
                let Some(at) = active_turn.as_mut() else { continue; };
                let tid = at.turn.id();
                match pcm_ev {
                    Some(SpeechInput::WakeupPcm(wpcm)) => {
                        if let CapturePhase::SchemeAWindow { wakeup_pcm, .. } = &mut at.phase {
                            if wakeup_pcm.len() < MAX_WAKEUP_PCM_BYTES {
                                let take = (MAX_WAKEUP_PCM_BYTES - wakeup_pcm.len()).min(wpcm.len());
                                wakeup_pcm.extend_from_slice(&wpcm[..take]);
                            }
                        }
                    }
                    Some(SpeechInput::WakeupEnd) => {
                        if let CapturePhase::SchemeAWindow { deadline, .. } = &mut at.phase {
                            if deadline.is_none() {
                                *deadline = Some(Instant::now() + Duration::from_millis(scheme_a_ms));
                            }
                        }
                    }
                    Some(SpeechInput::Pcm(pcm)) => {
                        let rms = rms_s16le(&pcm);
                        match &mut at.phase {
                            CapturePhase::SchemeAWindow {
                                deadline,
                                bytes_seen,
                                speech_chunks,
                                max_rms,
                                buffered,
                                wakeup_pcm,
                                ..
                            } => {
                                if deadline.is_none() {
                                    *deadline = Some(Instant::now() + Duration::from_millis(scheme_a_ms));
                                }
                                *bytes_seen += pcm.len();
                                if rms > *max_rms {
                                    *max_rms = rms;
                                }
                                if *bytes_seen > 2560 && rms >= speech_rms_threshold {
                                    *speech_chunks += 1;
                                }
                                buffered.push(pcm);

                                let trigger_oneshot = *speech_chunks >= 2
                                    || (*speech_chunks >= 1 && rms >= speech_rms_threshold * 1.9);
                                if trigger_oneshot {
                                    let buf_chunks = std::mem::take(buffered);
                                    let w_bytes = std::mem::take(wakeup_pcm);
                                    let total_bytes: usize = buf_chunks.iter().map(|c| c.len()).sum();
                                    eprintln!(
                                        "[scheme-a] turn={tid} decision=oneshot max_rms={:.0} buffered_bytes={total_bytes} wakeup_bytes={}",
                                        *max_rms,
                                        w_bytes.len()
                                    );
                                    let mut payload = json!({
                                        "type": "turn_start",
                                        "turn_id": tid,
                                        "activation": "wakeup",
                                    });
                                    if w_bytes.len() >= 8000 {
                                        payload["wakeup_pcm_b64"] = Value::String(b64_encode(&w_bytes));
                                    }
                                    send_json(&outbound_tx, payload);
                                    for ch in buf_chunks {
                                        let _ = outbound_tx.try_send(Message::Binary(ch.into()));
                                    }
                                    led_show(LED_USER_SPEAKING).await;
                                    at.phase = CapturePhase::Streaming {
                                        speech_detected: true,
                                        cloud_speech_started: false,
                                        last_speech_at: Some(Instant::now()),
                                        idle_deadline: Instant::now() + Duration::from_secs(16),
                                        sent_bytes: total_bytes,
                                    };
                                }
                            }
                            CapturePhase::Streaming {
                                speech_detected,
                                last_speech_at,
                                sent_bytes,
                                ..
                            } => {
                                if rms >= speech_rms_threshold {
                                    if !*speech_detected {
                                        *speech_detected = true;
                                        led_show(LED_USER_SPEAKING).await;
                                    }
                                    *last_speech_at = Some(Instant::now());
                                }
                                *sent_bytes += pcm.len();
                                let _ = outbound_tx.try_send(Message::Binary(pcm.into()));
                            }
                        }
                    }
                    Some(SpeechInput::End) => {
                        let mut finished = active_turn.take().unwrap();
                        match finished.phase {
                            CapturePhase::SchemeAWindow { max_rms, bytes_seen, wakeup_pcm, .. } => {
                                eprintln!(
                                    "[scheme-a] turn={tid} stream ended early -> bare_wakeup (max_rms={max_rms:.0} bytes={bytes_seen} wakeup_bytes={})",
                                    wakeup_pcm.len()
                                );
                                let _ = finished.turn.stop_capture().await;
                                let mut payload = json!({"type": "bare_wakeup", "turn_id": tid});
                                if wakeup_pcm.len() >= 8000 {
                                    payload["wakeup_pcm_b64"] = Value::String(b64_encode(&wakeup_pcm));
                                }
                                awaiting_reply = true;
                                send_json(&outbound_tx, payload);
                            }
                            CapturePhase::Streaming { sent_bytes, .. } => {
                                eprintln!("[main] turn={tid} mipns stream ended ({sent_bytes}B)");
                                awaiting_reply = true;
                                send_json(&outbound_tx, json!({"type": "audio_end", "turn_id": tid}));
                                led_show(LED_THINKING).await;
                            }
                        }
                    }
                    Some(SpeechInput::Cancelled) | None => {
                        eprintln!("[main] turn={tid} capture cancelled");
                        active_turn = None;
                    }
                }
            }

            // 3. Cancellable drain wait for finishing aplay playback
            _ = async {
                match draining.as_mut() {
                    Some((dp, _)) => dp.wait_done().await,
                    None => std::future::pending().await,
                }
            } => {
                if let Some((_, action)) = draining.take() {
                    if let Some(pend) = pending_audio.take() {
                        begin_audio_playback(
                            &mut player,
                            &speech_handle,
                            current_turn_id,
                            &mut current_audio_kind,
                            &pend.kind,
                            pend.sample_rate,
                            &pend.title,
                            pend.buffered,
                        )
                        .await;
                    } else {
                        match action {
                            DrainAction::ContinueDialog(tid) => {
                                led_shut(LED_SPEAKING).await;
                                if tid == current_turn_id && ws_connected {
                                    eprintln!("[main] playback drained -> opening followup capture (turn={tid})");
                                    if let Err(e) = speech_handle.continue_dialog(tid).await {
                                        eprintln!("[main] continue_dialog err: {e}");
                                        led_cleanup().await;
                                    } else {
                                        led_show(LED_LISTENING).await;
                                        awaiting_followup = Some((tid, Instant::now() + Duration::from_secs(6)));
                                        if !request_followup_capture().await {
                                            awaiting_followup = None;
                                            let _ = speech_handle.finish_dialog(tid).await;
                                            led_cleanup().await;
                                        }
                                    }
                                }
                            }
                            DrainAction::FinishDialog(tid) => {
                                led_cleanup().await;
                                let _ = speech_handle.finish_dialog(tid).await;
                            }
                            DrainAction::None => {
                                eprintln!("[main] music playback finished cleanly");
                            }
                        }
                    }
                }
            }

            // 4. Cloud WebSocket events
            cev = inbound_rx.recv() => {
                let Some(cev) = cev else { break; };
                match cev {
                    CloudEvent::Connected => {
                        ws_connected = true;
                        eprintln!("[main] cloud realtime gateway connected");
                    }
                    CloudEvent::Disconnected => {
                        ws_connected = false;
                        awaiting_reply = false;
                        pending_audio = None;
                        eprintln!("[main] cloud realtime gateway disconnected");
                        player.abort_now().await;
                        if let Some((dp, _)) = draining.take() {
                            dp.abort_now().await;
                        }
                        if let Some(mut at) = active_turn.take() {
                            let tid = at.turn.id();
                            let _ = at.turn.stop_capture().await;
                            let _ = speech_handle.finish_dialog(tid).await;
                        }
                        awaiting_followup = None;
                        led_cleanup().await;
                    }
                    CloudEvent::Audio(pcm) => {
                        if let Some(pend) = pending_audio.as_mut() {
                            if pend.buffered.len() < 256 {
                                pend.buffered.push(pcm);
                            }
                        } else if player.is_active() {
                            player.write(pcm);
                        }
                    }
                    CloudEvent::Text(val) => {
                        let mtype = val.get("type").and_then(Value::as_str).unwrap_or("");
                        match mtype {
                            "hello_ok" => {
                                eprintln!("[main] hello_ok: {val}");
                            }
                            "vad" => {
                                let state = val.get("state").and_then(Value::as_str).unwrap_or("");
                                let tid = val.get("turn_id").and_then(Value::as_u64).unwrap_or(0);
                                if let Some(at) = active_turn.as_mut() {
                                    if at.turn.id() == tid {
                                        if state == "speech_started" {
                                            if let CapturePhase::Streaming { speech_detected, cloud_speech_started, last_speech_at, .. } = &mut at.phase {
                                                *speech_detected = true;
                                                *cloud_speech_started = true;
                                                *last_speech_at = Some(Instant::now());
                                            }
                                            led_show(LED_USER_SPEAKING).await;
                                        } else if state == "speech_stopped" {
                                            eprintln!("[main] cloud server_vad speech_stopped turn={tid}");
                                            if let Some(mut finished) = active_turn.take() {
                                                let _ = finished.turn.stop_capture().await;
                                            }
                                            awaiting_reply = true;
                                            led_shut(LED_USER_SPEAKING).await;
                                            led_show(LED_THINKING).await;
                                        }
                                    }
                                }
                            }
                            "audio_start" => {
                                let kind = val.get("kind").and_then(Value::as_str).unwrap_or("speech");
                                let tid = val.get("turn_id").and_then(Value::as_u64).unwrap_or(0);
                                let sr = val.get("sample_rate").and_then(Value::as_u64).unwrap_or(24000) as u32;
                                let title = val.get("title").and_then(Value::as_str).unwrap_or("");
                                if tid != 0 && tid != current_turn_id {
                                    continue;
                                }
                                awaiting_reply = false;
                                pending_audio = None;
                                if kind == "music" && draining.is_some() {
                                    // Let spoken reply finish draining cleanly without blocking select! / wakeup
                                    pending_audio = Some(PendingAudioStart {
                                        kind: kind.to_string(),
                                        sample_rate: sr,
                                        title: title.to_string(),
                                        deadline: Instant::now() + Duration::from_secs(3),
                                        buffered: Vec::new(),
                                    });
                                } else {
                                    if let Some((dp, _)) = draining.take() {
                                        dp.abort_now().await;
                                    }
                                    begin_audio_playback(
                                        &mut player,
                                        &speech_handle,
                                        current_turn_id,
                                        &mut current_audio_kind,
                                        kind,
                                        sr,
                                        title,
                                        Vec::new(),
                                    )
                                    .await;
                                }
                            }
                            "audio_end" => {
                                let kind = val.get("kind").and_then(Value::as_str).unwrap_or("speech");
                                let tid = val.get("turn_id").and_then(Value::as_u64).unwrap_or(0);
                                let cont = val.get("continue_dialog").and_then(Value::as_bool).unwrap_or(false);
                                if tid != 0 && tid != current_turn_id && kind != "music" {
                                    continue;
                                }
                                awaiting_reply = false;
                                if pending_audio.as_ref().is_some_and(|p| p.kind == kind) {
                                    // Flush pending short audio if audio_end arrived before drain finished
                                    if let Some((dp, _)) = draining.take() {
                                        dp.abort_now().await;
                                    }
                                    if let Some(pend) = pending_audio.take() {
                                        begin_audio_playback(
                                            &mut player,
                                            &speech_handle,
                                            current_turn_id,
                                            &mut current_audio_kind,
                                            &pend.kind,
                                            pend.sample_rate,
                                            &pend.title,
                                            pend.buffered,
                                        )
                                        .await;
                                    }
                                }
                                let action = if kind == "music" {
                                    DrainAction::None
                                } else if cont {
                                    DrainAction::ContinueDialog(current_turn_id)
                                } else {
                                    DrainAction::FinishDialog(current_turn_id)
                                };
                                if let Some(dp) = player.take_draining() {
                                    draining = Some((dp, action));
                                } else {
                                    match action {
                                        DrainAction::ContinueDialog(t) => {
                                            led_shut(LED_SPEAKING).await;
                                            let _ = speech_handle.continue_dialog(t).await;
                                            led_show(LED_LISTENING).await;
                                            awaiting_followup = Some((t, Instant::now() + Duration::from_secs(6)));
                                            if !request_followup_capture().await {
                                                awaiting_followup = None;
                                                let _ = speech_handle.finish_dialog(t).await;
                                                led_cleanup().await;
                                            }
                                        }
                                        DrainAction::FinishDialog(t) => {
                                            led_cleanup().await;
                                            let _ = speech_handle.finish_dialog(t).await;
                                        }
                                        DrainAction::None => {}
                                    }
                                }
                            }
                            "device_cmd" => {
                                let cmd = val.get("cmd").and_then(Value::as_str).unwrap_or("");
                                let v = val.get("value").and_then(Value::as_i64).map(|x| x as i32);
                                eprintln!("[main] device_cmd={cmd} value={v:?}");
                                if cmd == "stop_music" || cmd == "stop_audio" {
                                    pending_audio = None;
                                    player.abort_now().await;
                                    if let Some((dp, _)) = draining.take() {
                                        dp.abort_now().await;
                                    }
                                } else {
                                    handle_volume_cmd(cmd, v).await;
                                }
                            }
                            _ => {}
                        }
                    }
                }
            }

            // 5. Timers
            _ = tick.tick() => {
                let now = Instant::now();

                let mut action_due: Option<&'static str> = None;
                if let Some(at) = active_turn.as_ref() {
                    match &at.phase {
                        CapturePhase::SchemeAWindow { deadline, outer_deadline, .. } => {
                            if deadline.is_some_and(|d| now >= d) || now >= *outer_deadline {
                                action_due = Some("bare_wakeup");
                            }
                        }
                        CapturePhase::Streaming { cloud_speech_started, last_speech_at, idle_deadline, .. } => {
                            if !*cloud_speech_started && now >= *idle_deadline {
                                action_due = Some("idle_timeout");
                            } else if *cloud_speech_started {
                                if let Some(last) = last_speech_at {
                                    if now.duration_since(*last) >= Duration::from_millis(2400) {
                                        action_due = Some("local_silence_end");
                                    }
                                }
                            }
                        }
                    }
                }

                if let Some(kind) = action_due {
                    if let Some(mut at) = active_turn.take() {
                        let tid = at.turn.id();
                        match kind {
                            "bare_wakeup" => {
                                let mut payload = json!({"type": "bare_wakeup", "turn_id": tid});
                                if let CapturePhase::SchemeAWindow { max_rms, bytes_seen, wakeup_pcm, .. } = at.phase {
                                    eprintln!(
                                        "[scheme-a] turn={tid} decision=bare_wakeup max_rms={max_rms:.0} bytes_seen={bytes_seen} wakeup_bytes={}",
                                        wakeup_pcm.len()
                                    );
                                    if wakeup_pcm.len() >= 8000 {
                                        payload["wakeup_pcm_b64"] = Value::String(b64_encode(&wakeup_pcm));
                                    }
                                }
                                let _ = at.turn.stop_capture().await;
                                awaiting_reply = true;
                                send_json(&outbound_tx, payload);
                            }
                            "idle_timeout" => {
                                eprintln!("[main] turn={tid} followup idle timeout -> ending session");
                                let _ = at.turn.stop_capture().await;
                                let _ = speech_handle.finish_dialog(tid).await;
                                send_json(&outbound_tx, json!({"type": "session_end", "reason": "idle_timeout"}));
                                led_cleanup().await;
                            }
                            "local_silence_end" => {
                                eprintln!("[main] turn={tid} local silence fallback -> audio_end");
                                let _ = at.turn.stop_capture().await;
                                awaiting_reply = true;
                                send_json(&outbound_tx, json!({"type": "audio_end", "turn_id": tid}));
                                led_shut(LED_USER_SPEAKING).await;
                                led_show(LED_THINKING).await;
                            }
                            _ => {}
                        }
                    }
                }

                if pending_audio.as_ref().is_some_and(|p| now >= p.deadline) {
                    if let Some((dp, _)) = draining.take() {
                        dp.abort_now().await;
                    }
                    if let Some(pend) = pending_audio.take() {
                        begin_audio_playback(
                            &mut player,
                            &speech_handle,
                            current_turn_id,
                            &mut current_audio_kind,
                            &pend.kind,
                            pend.sample_rate,
                            &pend.title,
                            pend.buffered,
                        )
                        .await;
                    }
                }

                if let Some((tid, dl)) = awaiting_followup {
                    if now >= dl {
                        eprintln!("[main] awaiting_followup timed out for turn={tid}");
                        awaiting_followup = None;
                        let _ = speech_handle.finish_dialog(tid).await;
                        send_json(&outbound_tx, json!({"type": "session_end", "reason": "followup_timeout"}));
                        led_cleanup().await;
                    }
                }
            }
        }
    }

    player.abort_now().await;
    led_cleanup().await;
    Ok(())
}
