use std::process::Stdio;
use std::time::Duration;

use tokio::io::AsyncWriteExt;
use tokio::process::Command;
use tokio::sync::mpsc::error::TrySendError;
use tokio::sync::{mpsc, oneshot};
use tokio::time::sleep;

pub const LED_THINKING: u8 = 2;
pub const LED_LISTENING: u8 = 3;
pub const LED_USER_SPEAKING: u8 = 4;
pub const LED_SPEAKING: u8 = 5;

const PLAYER_QUEUE_CAPACITY: usize = 512;

pub struct DrainingPlayer {
    abort_tx: Option<oneshot::Sender<()>>,
    done_rx: oneshot::Receiver<()>,
}

impl DrainingPlayer {
    pub async fn wait_done(&mut self) {
        let _ = (&mut self.done_rx).await;
    }

    pub async fn abort_now(mut self) {
        if let Some(tx) = self.abort_tx.take() {
            let _ = tx.send(());
        }
        let _ = tokio::time::timeout(Duration::from_millis(400), self.done_rx).await;
    }
}

pub struct AudioPlayer {
    pcm_tx: Option<mpsc::Sender<Vec<u8>>>,
    abort_tx: Option<oneshot::Sender<()>>,
    done_rx: Option<oneshot::Receiver<()>>,
    sample_rate: u32,
}

impl AudioPlayer {
    pub fn new() -> Self {
        Self {
            pcm_tx: None,
            abort_tx: None,
            done_rx: None,
            sample_rate: 24000,
        }
    }

    pub fn is_active(&self) -> bool {
        self.pcm_tx.is_some()
    }

    pub async fn start(&mut self, sample_rate: u32) {
        self.abort_now().await;
        self.sample_rate = if sample_rate > 0 { sample_rate } else { 24000 };
        let res = Command::new("aplay")
            .args([
                "-q",
                "-t",
                "raw",
                "-f",
                "S16_LE",
                "-r",
                &self.sample_rate.to_string(),
                "-c",
                "1",
                "--buffer-time=250000",
                "-",
            ])
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn();
        match res {
            Ok(mut child) => {
                let (pcm_tx, mut pcm_rx) = mpsc::channel::<Vec<u8>>(PLAYER_QUEUE_CAPACITY);
                let (abort_tx, mut abort_rx) = oneshot::channel::<()>();
                let (done_tx, done_rx) = oneshot::channel::<()>();
                tokio::spawn(async move {
                    let mut aborted = false;
                    if let Some(mut stdin) = child.stdin.take() {
                        loop {
                            tokio::select! {
                                biased;
                                _ = &mut abort_rx => {
                                    aborted = true;
                                    break;
                                }
                                chunk = pcm_rx.recv() => {
                                    let Some(pcm) = chunk else {
                                        break;
                                    };
                                    if pcm.is_empty() {
                                        continue;
                                    }
                                    let write_res = tokio::select! {
                                        biased;
                                        _ = &mut abort_rx => {
                                            aborted = true;
                                            break;
                                        }
                                        res = stdin.write_all(&pcm) => res,
                                    };
                                    if let Err(e) = write_res {
                                        eprintln!("[audio] aplay write error: {e}");
                                        break;
                                    }
                                }
                            }
                        }
                        drop(stdin);
                    }
                    if aborted {
                        let _ = child.kill().await;
                        let _ = child.wait().await;
                    } else {
                        tokio::select! {
                            biased;
                            _ = &mut abort_rx => {
                                let _ = child.kill().await;
                                let _ = child.wait().await;
                            }
                            _ = child.wait() => {}
                        }
                    }
                    let _ = done_tx.send(());
                });
                self.pcm_tx = Some(pcm_tx);
                self.abort_tx = Some(abort_tx);
                self.done_rx = Some(done_rx);
            }
            Err(e) => {
                eprintln!("[audio] failed to spawn aplay: {e}");
            }
        }
    }

    /// Non-blocking enqueue so the main tokio::select! loop (wakeup barge-in!) NEVER stalls on ALSA.
    pub fn write(&mut self, pcm: Vec<u8>) {
        if pcm.is_empty() {
            return;
        }
        if let Some(tx) = self.pcm_tx.as_ref() {
            match tx.try_send(pcm) {
                Ok(()) => {}
                Err(TrySendError::Full(_)) => {
                    eprintln!("[audio] aplay queue full, dropping frame to keep wakeup responsive");
                }
                Err(TrySendError::Closed(_)) => {
                    self.pcm_tx = None;
                }
            }
        }
    }

    /// Close PCM queue so the writer task flushes remaining frames, closes aplay stdin, and drains ALSA cleanly
    /// while remaining instantaneously interruptible via wakeup barge-in.
    pub fn take_draining(&mut self) -> Option<DrainingPlayer> {
        drop(self.pcm_tx.take());
        let done_rx = self.done_rx.take()?;
        let abort_tx = self.abort_tx.take();
        Some(DrainingPlayer { abort_tx, done_rx })
    }

    pub async fn abort_now(&mut self) {
        drop(self.pcm_tx.take());
        if let Some(tx) = self.abort_tx.take() {
            let _ = tx.send(());
        }
        if let Some(rx) = self.done_rx.take() {
            let _ = tokio::time::timeout(Duration::from_millis(400), rx).await;
        }
    }
}

pub fn rms_s16le(pcm: &[u8]) -> f32 {
    if pcm.len() < 2 {
        return 0.0;
    }
    let mut sum: f64 = 0.0;
    let mut n: usize = 0;
    for chunk in pcm.chunks_exact(2) {
        let s = i16::from_le_bytes([chunk[0], chunk[1]]) as f64;
        sum += s * s;
        n += 1;
    }
    if n == 0 {
        0.0
    } else {
        (sum / n as f64).sqrt() as f32
    }
}

pub async fn run_shell(cmd: &str) -> Option<String> {
    let out = Command::new("/bin/sh")
        .arg("-c")
        .arg(cmd)
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .output()
        .await
        .ok()?;
    if out.status.success() {
        Some(String::from_utf8_lossy(&out.stdout).to_string())
    } else {
        None
    }
}

pub async fn led_show(id: u8) {
    let _ = run_shell(&format!("/bin/show_led {id} >/dev/null 2>&1")).await;
}

pub async fn led_shut(id: u8) {
    let _ = run_shell(&format!("/bin/shut_led {id} >/dev/null 2>&1")).await;
}

pub async fn led_cleanup() {
    let _ = run_shell("/bin/shut_led 5; /bin/shut_led 2; /bin/shut_led 4; /bin/shut_led 3 >/dev/null 2>&1").await;
}

pub async fn blink_ready() {
    led_show(LED_LISTENING).await;
    sleep(Duration::from_millis(250)).await;
    led_shut(LED_LISTENING).await;
}

pub async fn request_followup_capture() -> bool {
    sleep(Duration::from_millis(100)).await;
    if let Some(out) = run_shell(r#"ubus -t 1 -S call pnshelper event_notify '{"src":1,"event":0}'"#).await {
        if out.contains("\"code\":0") || out.contains("\"code\": 0") {
            return true;
        }
        eprintln!("[audio] pnshelper followup rejected: {}", out.trim());
    } else {
        eprintln!("[audio] pnshelper followup ubus call failed");
    }
    false
}

pub async fn get_volume_pct() -> i32 {
    if let Some(out) = run_shell("amixer sget mysoftvol 2>/dev/null | awk -F'[][]' '/%/ {print $2; exit}' | tr -d '%'").await {
        if let Ok(v) = out.trim().parse::<i32>() {
            return v;
        }
    }
    30
}

pub async fn handle_volume_cmd(cmd: &str, value: Option<i32>) {
    let cur = get_volume_pct().await;
    let target = match cmd {
        "volume_up" => (cur + 10).min(100),
        "volume_down" => (cur - 10).max(5),
        "set_volume" => value.unwrap_or(cur).clamp(5, 100),
        _ => return,
    };
    let _ = run_shell(&format!("amixer sset mysoftvol {target}% >/dev/null 2>&1")).await;
    eprintln!("[audio] volume {cur}% -> {target}%");
}
