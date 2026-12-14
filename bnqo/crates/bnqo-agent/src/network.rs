//! Passive, per-interface rates. No packet capture or client identifiers.

use std::collections::BTreeMap;
use std::time::Instant;

use serde::Serialize;

#[derive(Debug, Clone, Serialize)]
pub struct NetworkSample {
    pub capacity_ready: bool,
    pub xray: Option<crate::xray_stats::Rates>,
    sampled_at: String,
    interval_ms: u64,
    interfaces: Vec<Interface>,
    tcp: BTreeMap<&'static str, u64>,
    busiest_cpu_pct: Option<f64>,
    cpu_steal_pct: Option<f64>,
    conntrack_count: Option<u64>,
    conntrack_max: Option<u64>,
}

#[derive(Debug, Clone, Serialize)]
struct Interface {
    name: String,
    rx_bps: u64,
    tx_bps: u64,
    rx_errors: u64,
    tx_errors: u64,
    rx_drops: u64,
    tx_drops: u64,
}

#[derive(Default)]
pub struct Reader {
    previous: Option<(Instant, Counters)>,
}

#[derive(Default)]
struct Counters {
    interfaces: BTreeMap<(String, u32), [u64; 6]>,
    tcp: BTreeMap<&'static str, u64>,
    cpu: BTreeMap<String, [u64; 3]>,
}

fn read(path: &str) -> String {
    std::fs::read_to_string(path).unwrap_or_default()
}

fn number(path: &str) -> Option<u64> {
    read(path).trim().parse().ok()
}

fn collect() -> Counters {
    let mut counters = Counters::default();
    for (name, rest) in read("/proc/net/dev")
        .lines()
        .filter_map(|line| line.split_once(':'))
    {
        let name = name.trim();
        if name == "lo"
            || name.is_empty()
            || name.len() > 15
            || !name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
        {
            continue;
        }
        let Some(index) = number(&format!("/sys/class/net/{name}/ifindex")) else {
            continue;
        };
        let values: Vec<u64> = rest
            .split_whitespace()
            .map(str::parse)
            .collect::<Result<_, _>>()
            .unwrap_or_default();
        if values.len() >= 12 {
            counters.interfaces.insert(
                (name.into(), index as u32),
                [
                    values[0], values[8], values[2], values[10], values[3], values[11],
                ],
            );
        }
    }

    for (file, section, fields) in [
        (
            "/proc/net/snmp",
            "Tcp:",
            &[
                ("RetransSegs", "retransmits"),
                ("AttemptFails", "failed_connects"),
                ("EstabResets", "established_resets"),
                ("CurrEstab", "established"),
            ][..],
        ),
        (
            "/proc/net/netstat",
            "TcpExt:",
            &[
                ("ListenOverflows", "listen_overflows"),
                ("ListenDrops", "listen_drops"),
                ("TCPSynRetrans", "syn_retransmits"),
            ][..],
        ),
    ] {
        let raw = read(file);
        let mut lines = raw.lines().filter_map(|line| line.strip_prefix(section));
        if let (Some(keys), Some(values)) = (lines.next(), lines.next()) {
            for (key, value) in keys.split_whitespace().zip(values.split_whitespace()) {
                if let Some((_, label)) = fields.iter().find(|(field, _)| *field == key) {
                    if let Ok(value) = value.parse() {
                        counters.tcp.insert(*label, value);
                    }
                }
            }
        }
    }
    for line in read("/proc/stat")
        .lines()
        .take_while(|line| line.starts_with("cpu"))
    {
        let mut fields = line.split_whitespace();
        let Some(name) = fields.next() else { continue };
        let values: Vec<u64> = fields
            .take(8)
            .map(str::parse)
            .collect::<Result<_, _>>()
            .unwrap_or_default();
        if values.len() == 8 {
            counters.cpu.insert(
                name.into(),
                [values.iter().sum(), values[3] + values[4], values[7]],
            );
        }
    }
    counters
}

fn cpu_rates(current: &[u64; 3], previous: &[u64; 3]) -> Option<(f64, f64)> {
    let total = current[0].checked_sub(previous[0])?;
    let idle = current[1].checked_sub(previous[1])?;
    let steal = current[2].checked_sub(previous[2])?;
    let busy = total.checked_sub(idle)?.checked_sub(steal)?;
    (total > 0).then(|| {
        (
            busy as f64 * 100.0 / total as f64,
            steal as f64 * 100.0 / total as f64,
        )
    })
}

impl Reader {
    pub fn sample(&mut self) -> Option<NetworkSample> {
        let now = Instant::now();
        let current = collect();
        let Some((before, previous)) = self.previous.replace((now, current)) else {
            return None;
        };
        let interval_ms = now.duration_since(before).as_millis() as u64;
        let (_, current) = self.previous.as_ref()?;
        if !(100..=30_000).contains(&interval_ms) || current.cpu.is_empty() {
            return None;
        }
        let interfaces = current
            .interfaces
            .iter()
            .filter_map(|(key, curr)| {
                let prev = previous.interfaces.get(key)?;
                let delta = |i: usize| curr[i].checked_sub(prev[i]);
                let bps = |bytes: u64| bytes.saturating_mul(8_000) / interval_ms;
                Some(Interface {
                    name: key.0.clone(),
                    rx_bps: bps(delta(0)?),
                    tx_bps: bps(delta(1)?),
                    rx_errors: delta(2)?,
                    tx_errors: delta(3)?,
                    rx_drops: delta(4)?,
                    tx_drops: delta(5)?,
                })
            })
            .take(64)
            .collect();
        let tcp = current
            .tcp
            .iter()
            .filter_map(|(&key, &value)| {
                if key == "established" {
                    return Some((key, value));
                }
                Some((key, value.checked_sub(*previous.tcp.get(key)?)?))
            })
            .collect();
        let busy = current
            .cpu
            .iter()
            .filter(|(name, _)| *name != "cpu")
            .filter_map(|(name, value)| {
                cpu_rates(value, previous.cpu.get(name)?).map(|(busy, _)| busy)
            })
            .reduce(f64::max);
        let steal = current
            .cpu
            .get("cpu")
            .zip(previous.cpu.get("cpu"))
            .and_then(|(current, previous)| cpu_rates(current, previous))
            .map(|(_, steal)| steal);
        Some(NetworkSample {
            capacity_ready: false,
            xray: None,
            sampled_at: crate::model::utc_now_iso(),
            interval_ms,
            interfaces,
            tcp,
            busiest_cpu_pct: busy,
            cpu_steal_pct: steal,
            conntrack_count: number("/proc/sys/net/netfilter/nf_conntrack_count"),
            conntrack_max: number("/proc/sys/net/netfilter/nf_conntrack_max"),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cpu_rates_measure_busy_and_steal_separately() {
        assert_eq!(
            cpu_rates(&[200, 80, 20], &[100, 50, 10]),
            Some((60.0, 10.0))
        );
        assert_eq!(cpu_rates(&[10, 4, 1], &[200, 80, 20]), None);
    }
}
