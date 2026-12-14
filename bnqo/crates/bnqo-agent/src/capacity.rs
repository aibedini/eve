//! Short, single-stream TCP measurements between configured agents.

use std::net::{Ipv4Addr, SocketAddr, SocketAddrV4};
use std::path::Path;
use std::sync::Arc;
use std::time::Duration;

use anyhow::{anyhow, ensure, Context, Result};
use bnqo_proto::ed25519;
use chrono::Utc;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::net::{TcpListener, TcpSocket};
use tokio::time::{timeout, timeout_at, Instant};

use crate::identity::Identity;
use crate::model::{parse_iso, utc_now_iso, LinkConfig, ValidatedJob};
use crate::Shared;

const TICKET_LIMIT: usize = 2048;
const BYTE_LIMIT: u64 = 128 * 1024 * 1024;
const SEND_TIME: Duration = Duration::from_secs(5);
const SESSION_TIME: Duration = Duration::from_secs(12);

#[derive(Deserialize)]
struct Permit {
    link_id: u64,
    sender_id: u64,
    receiver_id: u64,
    source: Ipv4Addr,
    destination: Ipv4Addr,
}

#[derive(Debug, Clone, Serialize)]
pub struct ResultSample {
    bytes: u64,
    duration_ms: u64,
    connect_ms: u64,
    tcp_rtt_us: Option<u32>,
    retransmits: Option<u32>,
    sampled_at: String,
}

fn matches_link(link: &LinkConfig, local: Ipv4Addr, peer: Ipv4Addr, peer_id: u64) -> bool {
    link.local_address
        .as_deref()
        .and_then(|addr| addr.parse().ok())
        == Some(local)
        && link.peer.address.parse::<Ipv4Addr>().ok() == Some(peer)
        && link.peer_id == Some(peer_id)
}

fn peer_key(link: &LinkConfig) -> Result<[u8; 32]> {
    let public = link.peer.pubkey.as_deref().context("missing-peer-key")?;
    ed25519::pubkey_from_b64(public).context("invalid-peer-key")
}

pub async fn send(
    job: &ValidatedJob,
    shared: &Shared,
    identity: &Identity,
) -> Result<ResultSample> {
    let _slot = shared.capacity_slot.try_acquire().context("test-busy")?;
    let permit: Permit = serde_json::from_value(job.params.clone()).context("invalid-permit")?;
    let (port, public) = {
        let state = shared.state.read().unwrap();
        ensure!(
            state.applied_version == job.config_version,
            "config-changed"
        );
        let config = state.config.as_ref().context("missing-config")?;
        let link = config
            .links
            .iter()
            .find(|link| link.link_id == permit.link_id)
            .context("link-not-configured")?;
        ensure!(
            permit.sender_id == identity.agent_id
                && matches_link(link, permit.source, permit.destination, permit.receiver_id),
            "peer-mismatch"
        );
        (link.peer.port, peer_key(link)?)
    };
    ensure!(Utc::now() < job.expires_at, "job-expired");
    let ticket = serde_json::to_vec(&job.signed).context("invalid-ticket")?;
    ensure!(ticket.len() <= TICKET_LIMIT, "ticket-too-large");
    timeout(
        SESSION_TIME,
        transfer(permit, port, &ticket, identity, public),
    )
    .await
    .context("test-timeout")?
}

fn proof_message(domain: &[u8], nonce: &[u8; 32], payload: &[u8]) -> Vec<u8> {
    [domain, nonce, payload].concat()
}

async fn transfer(
    permit: Permit,
    port: u16,
    ticket: &[u8],
    identity: &Identity,
    public: [u8; 32],
) -> Result<ResultSample> {
    let socket = TcpSocket::new_v4().context("socket-failed")?;
    socket
        .bind(SocketAddrV4::new(permit.source, 0).into())
        .context("source-bind-failed")?;
    let connect_start = Instant::now();
    let mut stream = timeout(
        Duration::from_secs(3),
        socket.connect(SocketAddrV4::new(permit.destination, port).into()),
    )
    .await
    .context("connect-timeout")?
    .context("connect-failed")?;
    let connect_ms = connect_start.elapsed().as_millis() as u64;
    stream
        .write_u16(ticket.len() as u16)
        .await
        .context("ticket-send-failed")?;
    stream
        .write_all(ticket)
        .await
        .context("ticket-send-failed")?;
    let mut nonce = [0; 32];
    stream
        .read_exact(&mut nonce)
        .await
        .context("peer-did-not-authorize")?;
    let mut challenge_proof = [0; 64];
    stream
        .read_exact(&mut challenge_proof)
        .await
        .context("missing-peer-proof")?;
    ed25519::verify(
        &public,
        &proof_message(b"BNQO-CAPACITY-CHALLENGE\0", &nonce, ticket),
        &challenge_proof,
    )
    .context("invalid-peer-proof")?;
    let proof = ed25519::sign(
        &identity.signing,
        &proof_message(b"BNQO-CAPACITY-SEND\0", &nonce, ticket),
    );
    stream
        .write_all(&proof)
        .await
        .context("peer-did-not-authorize")?;
    ensure!(
        stream.read_u8().await.context("peer-did-not-authorize")? == 1,
        "peer-did-not-authorize"
    );
    let mut buffer = vec![0u8; 64 * 1024];
    rand::RngCore::fill_bytes(&mut rand::thread_rng(), &mut buffer);
    let started = Instant::now();
    let end = started + SEND_TIME;
    let mut sent = 0u64;
    while sent < BYTE_LIMIT {
        let len = (BYTE_LIMIT - sent).min(buffer.len() as u64) as usize;
        match timeout_at(end, stream.write(&buffer[..len])).await {
            Ok(Ok(written)) if written > 0 => sent += written as u64,
            Err(_) => break,
            _ => return Err(anyhow!("transfer-failed")),
        }
    }
    stream.shutdown().await.context("transfer-failed")?;
    let bytes = stream.read_u64().await.context("missing-receiver-count")?;
    let duration_ms = started.elapsed().as_millis().max(1) as u64;
    let mut receipt = [0; 64];
    stream
        .read_exact(&mut receipt)
        .await
        .context("missing-receiver-proof")?;
    ed25519::verify(
        &public,
        &proof_message(b"BNQO-CAPACITY-RECEIVE\0", &nonce, &bytes.to_be_bytes()),
        &receipt,
    )
    .context("invalid-receiver-proof")?;
    ensure!(bytes > 0 && bytes == sent, "receiver-count-mismatch");
    let (tcp_rtt_us, retransmits) = bnqo_measure::service::tcp_details(&stream);
    Ok(ResultSample {
        bytes,
        duration_ms,
        connect_ms,
        tcp_rtt_us,
        retransmits,
        sampled_at: utc_now_iso(),
    })
}

pub async fn serve(
    listener: TcpListener,
    shared: Arc<Shared>,
    identity: Identity,
    state_dir: &Path,
) {
    loop {
        let (mut stream, source) = match listener.accept().await {
            Ok(connection) => connection,
            Err(error) => {
                tracing::warn!(%error, "capacity listener accept failed");
                tokio::time::sleep(Duration::from_secs(1)).await;
                continue;
            }
        };
        let SocketAddr::V4(source) = source else {
            continue;
        };
        let allowed_ip = shared
            .state
            .read()
            .unwrap()
            .config
            .as_ref()
            .is_some_and(|config| {
                config.links.iter().any(|link| {
                    link.local_address.is_some()
                        && link.peer.address.parse::<Ipv4Addr>().ok() == Some(*source.ip())
                })
            });
        if !allowed_ip {
            continue;
        }
        let Ok(_slot) = shared.capacity_slot.try_acquire() else {
            continue;
        };
        let Ok(SocketAddr::V4(local)) = stream.local_addr() else {
            continue;
        };
        let accepted = timeout(
            Duration::from_secs(3),
            authorize(
                &mut stream,
                *source.ip(),
                *local.ip(),
                &shared,
                &identity,
                state_dir,
            ),
        )
        .await;
        let Ok(Ok(nonce)) = accepted else { continue };
        let _ = timeout(SESSION_TIME, receive(&mut stream, &identity, nonce)).await;
    }
}

async fn authorize<S: AsyncRead + AsyncWrite + Unpin>(
    stream: &mut S,
    source: Ipv4Addr,
    local: Ipv4Addr,
    shared: &Shared,
    identity: &Identity,
    state_dir: &Path,
) -> Result<[u8; 32]> {
    let size = usize::from(stream.read_u16().await?);
    ensure!((1..=TICKET_LIMIT).contains(&size));
    let mut raw = vec![0; size];
    stream.read_exact(&mut raw).await?;
    let ticket: Value = serde_json::from_slice(&raw)?;
    let now = Utc::now();
    let expires = parse_iso(ticket["expires_at"].as_str().context("missing-expiry")?)
        .context("invalid-expiry")?;
    ensure!(expires > now && expires - now <= chrono::TimeDelta::seconds(150));
    ensure!(ticket["type"].as_str() == Some("RUN_CAPACITY"));
    let permit: Permit = serde_json::from_value(ticket["params"].clone())?;
    ensure!(
        permit.receiver_id == identity.agent_id
            && permit.source == source
            && local == permit.destination
    );
    let (job, public, config_version) = {
        let state = shared.state.read().unwrap();
        let job = crate::control::validate_job(&state, &ticket, &identity.cp_pubkey, now)?;
        let config = state.config.as_ref().context("missing-config")?;
        let link = config
            .links
            .iter()
            .find(|link| {
                link.link_id == permit.link_id
                    && matches_link(link, permit.destination, permit.source, permit.sender_id)
            })
            .context("link-not-configured")?;
        (job, peer_key(link)?, config.config_version)
    };
    let nonce: [u8; 32] = rand::random();
    stream.write_all(&nonce).await?;
    let challenge_proof = ed25519::sign(
        &identity.signing,
        &proof_message(b"BNQO-CAPACITY-CHALLENGE\0", &nonce, &raw),
    );
    stream.write_all(&challenge_proof).await?;
    let mut signature = [0; 64];
    stream.read_exact(&mut signature).await?;
    ed25519::verify(
        &public,
        &proof_message(b"BNQO-CAPACITY-SEND\0", &nonce, &raw),
        &signature,
    )?;
    let mut state = shared.state.write().unwrap();
    ensure!(
        state.applied_version == config_version
            && Utc::now() < job.expires_at
            && !state.executed_jobs().contains(&job.job_id)
    );
    state.mark_executed(&job.job_id);
    state.persist_executed(state_dir)?;
    Ok(nonce)
}

async fn receive<S: AsyncRead + AsyncWrite + Unpin>(
    stream: &mut S,
    identity: &Identity,
    nonce: [u8; 32],
) -> Result<()> {
    stream.write_u8(1).await?;
    let mut buffer = vec![0u8; 64 * 1024];
    let mut received = 0;
    loop {
        let size = stream.read(&mut buffer).await?;
        if size == 0 {
            break;
        }
        received += size as u64;
        ensure!(received <= BYTE_LIMIT);
    }
    stream.write_u64(received).await?;
    let receipt = ed25519::sign(
        &identity.signing,
        &proof_message(b"BNQO-CAPACITY-RECEIVE\0", &nonce, &received.to_be_bytes()),
    );
    stream.write_all(&receipt).await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::control::ControlState;
    use crate::model::CpConfig;
    use serde_json::json;
    use std::sync::RwLock;

    #[tokio::test]
    async fn capacity_requires_peer_proof_and_rejects_replayed_ticket() {
        let (cp, cp_public) = ed25519::generate_keypair();
        let (sender, sender_public) = ed25519::generate_keypair();
        let (receiver, receiver_public) = ed25519::generate_keypair();
        let receiver_identity = Identity {
            agent_id: 2,
            token: String::new(),
            cp_pubkey: cp_public,
            signing: receiver,
        };
        let mut state = ControlState::new();
        state.applied_version = 1;
        state.config = Some(serde_json::from_value::<CpConfig>(json!({
            "config_version": 1, "links": [{
                "link_id": 8, "peer_id": 1, "local_address": "127.0.0.1",
                "peer": {"address": "127.0.0.1", "pubkey": ed25519::pubkey_to_b64(&sender_public)},
                "direction": "b_to_a", "session_seed": ""
            }]
        })).unwrap());
        let shared = Shared {
            state: RwLock::new(state),
            host: Arc::new(RwLock::new(bnqo_measure::host::HostMetrics::default())),
            capacity_slot: tokio::sync::Semaphore::new(1),
        };
        let dir = tempfile::tempdir().unwrap();
        let mut ticket = json!({
            "job_id": "job_test", "type": "RUN_CAPACITY", "config_version": 1,
            "expires_at": (Utc::now() + chrono::TimeDelta::seconds(60)).to_rfc3339(),
            "params": {"link_id": 8, "sender_id": 1, "receiver_id": 2,
                       "source": "127.0.0.1", "destination": "127.0.0.1"},
        });
        let canonical = bnqo_proto::canonjson::canonical_json(&ticket);
        ticket["signature"] = json!(ed25519::sig_to_b64(&ed25519::sign(
            &cp,
            canonical.as_bytes()
        )));
        let raw = serde_json::to_vec(&ticket).unwrap();
        for attempt in 0..3 {
            let (mut client, mut server) = tokio::io::duplex(4096);
            let server_work = async {
                let ip = Ipv4Addr::LOCALHOST;
                let auth =
                    authorize(&mut server, ip, ip, &shared, &receiver_identity, dir.path()).await;
                if attempt == 1 {
                    receive(&mut server, &receiver_identity, auth.unwrap())
                        .await
                        .unwrap();
                } else {
                    assert!(auth.is_err());
                }
                drop(server);
            };
            let client_work = async {
                client.write_u16(raw.len() as u16).await.unwrap();
                client.write_all(&raw).await.unwrap();
                let mut challenge = [0; 32];
                if attempt == 2 {
                    assert!(client.read_exact(&mut challenge).await.is_err());
                    return;
                }
                client.read_exact(&mut challenge).await.unwrap();
                let mut challenge_proof = [0; 64];
                client.read_exact(&mut challenge_proof).await.unwrap();
                ed25519::verify(
                    &receiver_public,
                    &proof_message(b"BNQO-CAPACITY-CHALLENGE\0", &challenge, &raw),
                    &challenge_proof,
                )
                .unwrap();
                let proof = if attempt == 0 {
                    [0; 64]
                } else {
                    ed25519::sign(
                        &sender,
                        &proof_message(b"BNQO-CAPACITY-SEND\0", &challenge, &raw),
                    )
                };
                client.write_all(&proof).await.unwrap();
                if attempt == 0 {
                    assert!(client.read_u8().await.is_err());
                    return;
                }
                assert_eq!(client.read_u8().await.unwrap(), 1);
                client.write_all(b"hello").await.unwrap();
                client.shutdown().await.unwrap();
                assert_eq!(client.read_u64().await.unwrap(), 5);
                let mut receipt = [0; 64];
                client.read_exact(&mut receipt).await.unwrap();
                ed25519::verify(
                    &receiver_public,
                    &proof_message(b"BNQO-CAPACITY-RECEIVE\0", &challenge, &5u64.to_be_bytes()),
                    &receipt,
                )
                .unwrap();
            };
            tokio::join!(server_work, client_work);
        }
    }
}
