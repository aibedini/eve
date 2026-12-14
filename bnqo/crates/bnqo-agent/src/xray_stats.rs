//! Read Xray's local StatsService through the already installed Xray binary.

use std::collections::BTreeMap;
use std::process::Stdio;
use std::time::{Duration, Instant};

use serde::Serialize;
use serde_json::Value;
use tokio::io::AsyncReadExt;

#[derive(Debug, Clone, Serialize)]
pub struct Rates {
    sampled_at: String,
    interval_ms: u64,
    tags: Vec<TagRate>,
}

#[derive(Debug, Clone, Serialize)]
struct TagRate {
    side: String,
    tag: String,
    uplink_bps: Option<u64>,
    downlink_bps: Option<u64>,
}

type Counters = BTreeMap<(String, String), [Option<u64>; 2]>;

async fn query(binary: &str, port: u16, side: &str) -> Option<Value> {
    let mut child = tokio::process::Command::new(binary)
        .args([
            "api",
            "statsquery",
            "--server",
            &format!("127.0.0.1:{port}"),
            "--pattern",
            &format!("{side}>>>"),
        ])
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .stdout(Stdio::piped())
        .kill_on_drop(true)
        .spawn()
        .ok()?;
    let mut output = Vec::new();
    child
        .stdout
        .take()?
        .take(262_145)
        .read_to_end(&mut output)
        .await
        .ok()?;
    if output.len() > 262_144 || !child.wait().await.ok()?.success() {
        return None;
    }
    serde_json::from_slice(&output).ok()
}

fn counters(data: &Value, side: &str, output: &mut Counters) {
    let Some(rows) = data["stat"].as_array() else {
        return;
    };
    for row in rows {
        let Some(name) = row["name"].as_str() else {
            continue;
        };
        let parts: Vec<_> = name.split(">>>").collect();
        let [kind, tag, "traffic", flow] = parts.as_slice() else {
            continue;
        };
        if *kind != side || tag.is_empty() || tag.len() > 64 || tag.chars().any(char::is_control) {
            continue;
        }
        let direction = match *flow {
            "uplink" => 0,
            "downlink" => 1,
            _ => continue,
        };
        let value = row["value"]
            .as_u64()
            .or_else(|| row["value"].as_str()?.parse().ok())
            .or_else(|| row["value"].is_null().then_some(0));
        output.entry((side.into(), (*tag).into())).or_default()[direction] = value;
    }
}

pub async fn collect(binary: &str, port: u16, cache: &std::sync::RwLock<Option<Rates>>) {
    let mut tick = tokio::time::interval(Duration::from_secs(10));
    tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    let mut previous: Option<(Instant, Counters)> = None;
    loop {
        tick.tick().await;
        let current = tokio::time::timeout(Duration::from_secs(3), async {
            let mut rows = Counters::new();
            for side in ["inbound", "outbound"] {
                counters(&query(binary, port, side).await?, side, &mut rows);
            }
            Some(rows)
        })
        .await
        .ok()
        .flatten();
        let now = Instant::now();
        let latest = match current {
            Some(current) => {
                let result = previous.as_ref().and_then(|(stamp, old)| {
                    let interval_ms = now.duration_since(*stamp).as_millis() as u64;
                    if !(1_000..=30_000).contains(&interval_ms) {
                        return None;
                    }
                    let tags = current
                        .iter()
                        .filter_map(|(key, curr)| {
                            let before = old.get(key)?;
                            let rate = |i: usize| {
                                Some(
                                    curr[i]?.checked_sub(before[i]?)?.saturating_mul(8_000)
                                        / interval_ms,
                                )
                            };
                            Some(TagRate {
                                side: key.0.clone(),
                                tag: key.1.clone(),
                                uplink_bps: rate(0),
                                downlink_bps: rate(1),
                            })
                        })
                        .take(48)
                        .collect();
                    Some(Rates {
                        sampled_at: crate::model::utc_now_iso(),
                        interval_ms,
                        tags,
                    })
                });
                previous = Some((now, current));
                result
            }
            None => {
                previous = None;
                None
            }
        };
        *cache.write().unwrap() = latest;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn xray_stats_excludes_user_counters() {
        let mut output = Counters::new();
        counters(
            &serde_json::json!({"stat": [
                {"name": "user>>>customer@example.test>>>traffic>>>uplink", "value": "90"},
                {"name": "inbound>>>ss-in>>>traffic>>>uplink", "value": "10"},
                {"name": "inbound>>>ss-in>>>traffic>>>downlink", "value": 20}
            ]}),
            "inbound",
            &mut output,
        );
        assert_eq!(
            output.into_values().collect::<Vec<_>>(),
            vec![[Some(10), Some(20)]]
        );
    }
}
