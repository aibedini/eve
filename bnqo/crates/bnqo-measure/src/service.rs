//! TCP/TLS connect prober for service targets (contract §2.2
//! `profile.service_targets`, §2.4 `service_probes[]`).

use std::sync::Arc;
use std::time::{Duration, Instant};

use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::TcpStream;

/// Linux socket-local estimates for the actual test stream.
pub fn tcp_details(_stream: &TcpStream) -> (Option<u32>, Option<u32>) {
    #[cfg(target_os = "linux")]
    {
        use std::os::fd::AsRawFd;
        // The kernel fills a versioned prefix of this zero-initialized struct.
        let mut info: libc::tcp_info = unsafe { std::mem::zeroed() };
        let mut len = std::mem::size_of_val(&info) as libc::socklen_t;
        let status = unsafe {
            libc::getsockopt(_stream.as_raw_fd(), libc::IPPROTO_TCP, libc::TCP_INFO,
                             (&mut info as *mut libc::tcp_info).cast(), &mut len)
        };
        if status == 0 && len as usize >= std::mem::offset_of!(libc::tcp_info, tcpi_total_retrans) + 4 {
            return (Some(info.tcpi_rtt), Some(info.tcpi_total_retrans));
        }
    }
    (None, None)
}

#[derive(Debug, Clone)]
pub struct ServiceTarget {
    pub name: String,
    pub host: String,
    pub port: u16,
    pub tls: bool,
    /// Issue a bare HTTP/1.1 GET after connect/TLS and capture the status.
    pub http_get: bool,
    pub socks5_port: Option<u16>,
    pub path: String,
    pub sample_bytes: Option<u32>,
}

#[derive(Debug, Clone, serde::Serialize)]
pub struct ServiceProbeResult {
    pub ok: bool,
    pub tcp_ms: Option<f64>,
    pub tls_ms: Option<f64>,
    pub http_status: Option<u16>,
    pub response_ms: Option<f64>,
    pub download_mbps: Option<f64>,
    /// timeout | refused | reset | tls_error | connect_error | http_error
    pub error_class: Option<String>,
}

impl ServiceProbeResult {
    fn failed(error_class: &str) -> Self {
        ServiceProbeResult {
            ok: false,
            tcp_ms: None,
            tls_ms: None,
            http_status: None,
            response_ms: None,
            download_mbps: None,
            error_class: Some(error_class.to_string()),
        }
    }
}

fn ms(t: Instant) -> f64 {
    (t.elapsed().as_secs_f64() * 1000.0 * 100.0).round() / 100.0
}

fn classify_io(e: &std::io::Error) -> &'static str {
    use std::io::ErrorKind::*;
    match e.kind() {
        ConnectionRefused => "refused",
        ConnectionReset | ConnectionAborted => "reset",
        TimedOut => "timeout",
        _ => "connect_error",
    }
}

fn tls_connector() -> Arc<rustls::ClientConfig> {
    use std::sync::OnceLock;
    static CONNECTOR: OnceLock<Arc<rustls::ClientConfig>> = OnceLock::new();
    CONNECTOR
        .get_or_init(|| {
            let roots = rustls::RootCertStore::from_iter(
                webpki_roots::TLS_SERVER_ROOTS.iter().cloned(),
            );
            let cfg = rustls::ClientConfig::builder()
                .with_root_certificates(roots)
                .with_no_client_auth();
            Arc::new(cfg)
        })
        .clone()
}

/// Run one probe against `target`. `timeout` bounds each phase separately.
pub async fn probe(target: &ServiceTarget, timeout: Duration) -> ServiceProbeResult {
    let t0 = Instant::now();
    let connect = async {
        match target.socks5_port {
            Some(port) => connect_socks5(port, &target.host, target.port).await,
            None => TcpStream::connect((target.host.as_str(), target.port)).await,
        }
    };
    let stream = match tokio::time::timeout(timeout, connect).await {
        Ok(Ok(s)) => s,
        Ok(Err(e)) => return ServiceProbeResult::failed(classify_io(&e)),
        Err(_) => return ServiceProbeResult::failed("timeout"),
    };
    let tcp_ms = ms(t0);

    if !target.tls {
        let mut result = ServiceProbeResult {
            ok: true,
            tcp_ms: Some(tcp_ms),
            tls_ms: None,
            http_status: None,
            response_ms: None,
            download_mbps: None,
            error_class: None,
        };
        if target.http_get {
            measure_http(stream, target, timeout, t0, &mut result).await;
        }
        return result;
    }

    // TLS handshake phase.
    let t1 = Instant::now();
    let server_name = match rustls::pki_types::ServerName::try_from(target.host.clone()) {
        Ok(n) => n,
        Err(_) => return ServiceProbeResult::failed("tls_error"),
    };
    let connector = tokio_rustls::TlsConnector::from(tls_connector());
    let tls_stream = match tokio::time::timeout(
        timeout,
        connector.connect(server_name, stream),
    )
    .await
    {
        Ok(Ok(s)) => s,
        Ok(Err(e)) => {
            let mut r = ServiceProbeResult::failed(if e.to_string().contains("tls")
                || e.kind() == std::io::ErrorKind::InvalidData
            {
                "tls_error"
            } else {
                classify_io(&e)
            });
            r.tcp_ms = Some(tcp_ms);
            return r;
        }
        Err(_) => {
            let mut r = ServiceProbeResult::failed("timeout");
            r.tcp_ms = Some(tcp_ms);
            return r;
        }
    };
    let tls_ms = ms(t1);

    let mut result = ServiceProbeResult {
        ok: true,
        tcp_ms: Some(tcp_ms),
        tls_ms: Some(tls_ms),
        http_status: None,
        response_ms: None,
        download_mbps: None,
        error_class: None,
    };
    if target.http_get {
        measure_http(tls_stream, target, timeout, t0, &mut result).await;
    }
    result
}

async fn connect_socks5(local_port: u16, host: &str, port: u16) -> std::io::Result<TcpStream> {
    let error = || std::io::Error::new(std::io::ErrorKind::InvalidData, "SOCKS5 handshake failed");
    let name = host.as_bytes();
    if name.is_empty() || name.len() > 253 {
        return Err(error());
    }
    let mut socket = TcpStream::connect((std::net::Ipv4Addr::LOCALHOST, local_port)).await?;
    socket.write_all(&[5, 1, 0]).await?;
    let mut greeting = [0; 2];
    socket.read_exact(&mut greeting).await?;
    if greeting != [5, 0] {
        return Err(error());
    }
    let mut request = vec![5, 1, 0, 3, name.len() as u8];
    request.extend_from_slice(name);
    request.extend_from_slice(&port.to_be_bytes());
    socket.write_all(&request).await?;
    let mut reply = [0; 4];
    socket.read_exact(&mut reply).await?;
    if reply[..3] != [5, 0, 0] {
        return Err(error());
    }
    let address_len = match reply[3] {
        1 => 4,
        3 => usize::from(socket.read_u8().await?),
        4 => 16,
        _ => return Err(error()),
    };
    socket.read_exact(&mut [0; 257][..address_len + 2]).await?;
    Ok(socket)
}

async fn measure_http<S>(stream: S, target: &ServiceTarget, timeout: Duration, started: Instant,
                         result: &mut ServiceProbeResult)
where
    S: AsyncReadExt + AsyncWriteExt + Unpin,
{
    let attempt = tokio::time::timeout(timeout, http_exchange(stream, target, started, result)).await;
    let error = match attempt {
        Ok(Ok(())) => return,
        Ok(Err(error)) => error,
        Err(_) => "timeout",
    };
    result.ok = false;
    result.error_class = Some(error.into());
}

async fn http_exchange<S>(
    mut io: S, target: &ServiceTarget, started: Instant, result: &mut ServiceProbeResult,
) -> Result<(), &'static str>
where
    S: AsyncReadExt + AsyncWriteExt + Unpin,
{
    let range = target.sample_bytes.filter(|bytes| (16_384..=1_048_576).contains(bytes));
    if !target.path.starts_with('/') || target.path.contains(|c: char| c.is_whitespace() || c.is_control())
        || target.host.contains(|c: char| c.is_whitespace() || c.is_control())
    {
        return Err("http_target_invalid");
    }
    let range_header = range.map(|bytes| format!("Range: bytes=0-{}\r\n", bytes - 1)).unwrap_or_default();
    let req = format!("GET {} HTTP/1.1\r\nHost: {}\r\nUser-Agent: bnqo-agent\r\nAccept-Encoding: identity\r\n{}Connection: close\r\n\r\n",
                      target.path, target.host, range_header);
    io.write_all(req.as_bytes()).await.map_err(|e| classify_io(&e))?;
    let mut reader = BufReader::new(io);
    let mut line = Vec::new();
    let mut remaining = 8192u64;
    let mut length = None;
    let mut chunked = false;
    loop {
        line.clear();
        let size = (&mut reader).take(remaining).read_until(b'\n', &mut line).await
            .map_err(|e| classify_io(&e))?;
        if size == 0 || !line.ends_with(b"\n") {
            return Err("http_error");
        }
        if result.http_status.is_none() {
            let status = parse_http_status(&line).ok_or("http_error")?;
            result.http_status = Some(status);
            result.response_ms = Some(ms(started));
            // Existing direct probes check HTTP reachability. Proxy probes check the test endpoint.
            if target.socks5_port.is_some() && !(200..300).contains(&status) {
                return Err("http_status");
            }
            if range.is_none() {
                return Ok(());
            }
        } else if line == b"\r\n" || line == b"\n" {
            break;
        } else if let Ok(header) = std::str::from_utf8(&line) {
            if let Some((name, value)) = header.split_once(':') {
                if name.eq_ignore_ascii_case("content-length") {
                    length = value.trim().parse::<u32>().ok();
                }
                if name.eq_ignore_ascii_case("transfer-encoding") {
                    chunked = true;
                }
            }
        }
        remaining -= size as u64;
    }
    let bytes = range.filter(|bytes| Some(*bytes) == length && !chunked).ok_or("invalid_download_response")?;
    let count = tokio::io::copy(&mut reader.take(u64::from(bytes)), &mut tokio::io::sink()).await
        .map_err(|e| classify_io(&e))?;
    if count != u64::from(bytes) {
        return Err("incomplete_download");
    }
    // Include connect and response overhead. This is application goodput for this sample.
    result.download_mbps = Some(count as f64 * 8.0 / started.elapsed().as_secs_f64().max(0.001) / 1e6);
    Ok(())
}

/// Parse "HTTP/1.1 200 OK" -> 200.
pub fn parse_http_status(head: &[u8]) -> Option<u16> {
    let head = std::str::from_utf8(head).ok()?;
    let line = head.lines().next()?;
    if !line.starts_with("HTTP/") {
        return None;
    }
    line.split_whitespace().nth(1)?.parse().ok()
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    #[tokio::test]
    async fn bounded_http_download_checks_response() {
        let target = ServiceTarget {
            name: "sample".into(), host: "check.example.test".into(), port: 443,
            tls: true, http_get: true, socks5_port: Some(10808), path: "/sample".into(),
            sample_bytes: Some(16_384),
        };
        let (client, mut server) = tokio::io::duplex(32_768);
        let mut result = ServiceProbeResult::failed("initial");
        let server_work = async {
            let mut reader = BufReader::new(&mut server);
            let mut headers = Vec::new();
            loop {
                let mut line = Vec::new();
                reader.read_until(b'\n', &mut line).await.unwrap();
                if line == b"\r\n" { break }
                headers.extend(line);
            }
            assert!(String::from_utf8(headers).unwrap().contains("Range: bytes=0-16383"));
            server.write_all(b"HTTP/1.1 206 Partial Content\r\nContent-Length: 16384\r\n\r\n").await.unwrap();
            server.write_all(&[0; 16_384]).await.unwrap();
        };
        let (client_result, ()) = tokio::join!(http_exchange(client, &target, Instant::now(), &mut result), server_work);
        assert!(client_result.is_ok());
        assert_eq!(result.http_status, Some(206));
        assert!(result.download_mbps.unwrap() > 0.0);
    }

    #[test]
    fn http_status_parsing() {
        assert_eq!(parse_http_status(b"HTTP/1.1 200 OK\r\n"), Some(200));
        assert_eq!(parse_http_status(b"HTTP/2 404"), Some(404));
        assert_eq!(parse_http_status(b"garbage"), None);
        assert_eq!(parse_http_status(b""), None);
    }

    #[tokio::test]
    async fn tcp_probe_against_local_listener() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let accept = tokio::spawn(async move {
            let (mut s, _) = listener.accept().await.unwrap();
            let mut buf = [0u8; 1024];
            let _ = s.read(&mut buf).await;
            s.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
                .await
                .unwrap();
        });
        let target = ServiceTarget {
            name: "local".into(),
            host: "127.0.0.1".into(),
            port,
            tls: false,
            http_get: true,
            socks5_port: None,
            path: "/".into(),
            sample_bytes: None,
        };
        let r = probe(&target, Duration::from_secs(2)).await;
        assert!(r.ok, "unexpected error: {:?}", r.error_class);
        assert!(r.tcp_ms.is_some());
        assert_eq!(r.http_status, Some(200));
        accept.await.unwrap();
    }

    #[tokio::test]
    async fn refused_is_classified() {
        // Deterministic core: the io-error mapping itself.
        let e = std::io::Error::from(std::io::ErrorKind::ConnectionRefused);
        assert_eq!(classify_io(&e), "refused");

        // Live connect to a closed port. Most platforms RST immediately
        // ("refused"); Windows hosts behind a filtering firewall (incl. this
        // dev box) silently drop the SYN, surfacing as "timeout" instead.
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        drop(listener);
        let target = ServiceTarget {
            name: "closed".into(),
            host: "127.0.0.1".into(),
            port,
            tls: false,
            http_get: false,
            socks5_port: None,
            path: "/".into(),
            sample_bytes: None,
        };
        let r = probe(&target, Duration::from_millis(500)).await;
        assert!(!r.ok);
        assert!(
            matches!(r.error_class.as_deref(), Some("refused") | Some("timeout")),
            "unexpected error_class: {:?}",
            r.error_class
        );
    }

    #[tokio::test]
    async fn timeout_is_classified() {
        // 10.255.255.1 is non-routable; connect should hang -> timeout.
        let target = ServiceTarget {
            name: "blackhole".into(),
            host: "10.255.255.1".into(),
            port: 65000,
            tls: false,
            http_get: false,
            socks5_port: None,
            path: "/".into(),
            sample_bytes: None,
        };
        let r = probe(&target, Duration::from_millis(300)).await;
        assert!(!r.ok);
        assert_eq!(r.error_class.as_deref(), Some("timeout"));
    }
}
