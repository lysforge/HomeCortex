use std::process::Stdio;
use std::time::Duration;

use tokio::io::AsyncWriteExt;
use tokio::process::{Child, ChildStdin, Command};
use tokio::time::sleep;

pub const LED_THINKING: u8 = 2;
pub const LED_LISTENING: u8 = 3;
pub const LED_USER_SPEAKING: u8 = 4;
pub const LED_SPEAKING: u8 = 5;

pub struct AudioPlayer {
    child: Option<Child>,
    stdin: Option<ChildStdin>,
    sample_rate: u32,
}

impl AudioPlayer {
    pub fn new() -> Self {
        Self {
            child: None,
            stdin: None,
            sample_rate: 24000,
        }
    }

    pub fn is_active(&self) -> bool {
        self.child.is_some()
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
                self.stdin = child.stdin.take();
                self.child = Some(child);
            }
            Err(e) => {
                eprintln!("[audio] failed to spawn aplay: {e}");
            }
        }
    }

    pub async fn write(&mut self, pcm: &[u8]) {
        if pcm.is_empty() {
            return;
        }
        if let Some(stdin) = self.stdin.as_mut() {
            if let Err(e) = stdin.write_all(pcm).await {
                eprintln!("[audio] aplay write error: {e}");
                self.stdin = None;
            }
        }
    }

    /// Close stdin so aplay plays out its remaining ALSA buffer cleanly, and return the Child
    /// so the caller can wait for drain inside a tokio::select! (still interruptible by wakeup!).
    pub fn take_draining_child(&mut self) -> Option<Child> {
        drop(self.stdin.take());
        self.child.take()
    }

    #[allow(dead_code)]
    pub async fn finish_and_drain(&mut self) {
        if let Some(mut child) = self.take_draining_child() {
            let _ = tokio::time::timeout(Duration::from_secs(4), child.wait()).await;
            let _ = child.kill().await;
        }
    }

    pub async fn abort_now(&mut self) {
        drop(self.stdin.take());
        if let Some(mut child) = self.child.take() {
            let _ = child.kill().await;
            let _ = child.wait().await;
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
