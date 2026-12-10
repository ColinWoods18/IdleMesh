//! Mutual-TLS tunnel in front of the inference worker (interim answer to decision DEV 08).
//!
//! llama.cpp RPC has no encryption or authentication, so the worker never listens on the network. It
//! binds to loopback, and this tunnel is the only network-facing listener: TLS 1.3, and both ends
//! present a certificate pinned at enrollment. The device certificate is generated here and sent to
//! the coordinator as the device's public key; the coordinator's certificate comes back in the
//! enrollment reply. A connection from anything else fails the handshake and never reaches the
//! worker. Certificates are pinned by exact bytes, so there is no certificate authority to compromise;
//! removing a device on the coordinator stops it being dialled, and revocation stops the agent.

use crate::bulk;
use rustls::client::danger::HandshakeSignatureValid;
use rustls::crypto::{verify_tls12_signature, verify_tls13_signature, CryptoProvider, WebPkiSupportedAlgorithms};
use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{CertificateDer, PrivateKeyDer, UnixTime};
use rustls::server::danger::{ClientCertVerified, ClientCertVerifier};
use rustls::{CertificateError, DigitallySignedStruct, DistinguishedName, Error, ServerConfig, SignatureScheme};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use std::sync::Arc;
use std::time::Duration;

/// Asks whether this agent still answers (D-46). Like `bulk::MAGIC`, it is no llama.cpp RPC command and no HTTP.
const PING: u8 = 0xB8;
/// Connections a dialling agent keeps ready: one each for a model, a liveness probe and a speed test.
const SPARES: usize = 3;

pub struct Identity {
    pub cert_pem: String,
    pub key_pem: String,
}

/// A fresh ECDSA P-256 key and self-signed certificate for this device.
pub fn generate_identity(device_name: &str) -> Result<Identity, String> {
    let mut params = rcgen::CertificateParams::new(vec!["difa-device".to_string()]).map_err(|e| e.to_string())?;
    params.distinguished_name.push(rcgen::DnType::CommonName, format!("DIFA device {device_name}"));
    let key = rcgen::KeyPair::generate().map_err(|e| e.to_string())?;
    let cert = params.self_signed(&key).map_err(|e| e.to_string())?;
    Ok(Identity { cert_pem: cert.pem(), key_pem: key.serialize_pem() })
}

pub fn cert_der(pem: &str) -> Result<CertificateDer<'static>, String> {
    CertificateDer::from_pem_slice(pem.as_bytes()).map_err(|e| format!("bad certificate: {e:?}"))
}

/// Accepts exactly one client certificate, compared byte for byte, and checks the handshake signature.
#[derive(Debug)]
pub struct PinnedClient {
    cert: CertificateDer<'static>,
    algorithms: WebPkiSupportedAlgorithms,
}

impl PinnedClient {
    pub fn new(cert: CertificateDer<'static>, provider: &CryptoProvider) -> Self {
        PinnedClient { cert, algorithms: provider.signature_verification_algorithms }
    }
}

impl ClientCertVerifier for PinnedClient {
    fn root_hint_subjects(&self) -> &[DistinguishedName] {
        &[]
    }

    fn verify_client_cert(&self, end_entity: &CertificateDer<'_>, intermediates: &[CertificateDer<'_>],
                          _now: UnixTime) -> Result<ClientCertVerified, Error> {
        if intermediates.is_empty() && end_entity.as_ref() == self.cert.as_ref() {
            Ok(ClientCertVerified::assertion())
        } else {
            Err(Error::InvalidCertificate(CertificateError::ApplicationVerificationFailure))
        }
    }

    fn verify_tls12_signature(&self, message: &[u8], cert: &CertificateDer<'_>, dss: &DigitallySignedStruct)
                              -> Result<HandshakeSignatureValid, Error> {
        verify_tls12_signature(message, cert, dss, &self.algorithms)
    }

    fn verify_tls13_signature(&self, message: &[u8], cert: &CertificateDer<'_>, dss: &DigitallySignedStruct)
                              -> Result<HandshakeSignatureValid, Error> {
        verify_tls13_signature(message, cert, dss, &self.algorithms)
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.algorithms.supported_schemes()
    }
}

/// TLS 1.3 only, client certificate required and pinned.
pub fn server_config(device: &Identity, coordinator_cert_pem: &str) -> Result<ServerConfig, String> {
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let verifier = Arc::new(PinnedClient::new(cert_der(coordinator_cert_pem)?, &provider));
    let key = PrivateKeyDer::from_pem_slice(device.key_pem.as_bytes()).map_err(|e| format!("bad key: {e:?}"))?;
    ServerConfig::builder_with_provider(provider)
        .with_protocol_versions(&[&rustls::version::TLS13])
        .map_err(|e| e.to_string())?
        .with_client_cert_verifier(verifier)
        .with_single_cert(vec![cert_der(&device.cert_pem)?], key)
        .map_err(|e| e.to_string())
}

#[derive(Default)]
pub struct Counters {
    pub accepted: AtomicU64,
    pub rejected: AtomicU64,
    /// Bandwidth tests served (S5.2); one runs at a time.
    pub bandwidth_tests: AtomicU64,
    bandwidth_busy: AtomicBool,
}

/// Bind the listener now (so a bad address fails at startup) and serve on a background thread.
pub fn spawn(listen: &str, worker_port: u16, config: ServerConfig) -> Result<Arc<Counters>, String> {
    let std_listener = std::net::TcpListener::bind(listen).map_err(|e| format!("tunnel cannot listen on {listen}: {e}"))?;
    std_listener.set_nonblocking(true).map_err(|e| e.to_string())?;
    let counters = Arc::new(Counters::default());
    let c = counters.clone();
    let acceptor = tokio_rustls::TlsAcceptor::from(Arc::new(config));
    std::thread::Builder::new()
        .name("idlemesh-tunnel".into())
        .spawn(move || {
            let rt = tokio::runtime::Builder::new_multi_thread().worker_threads(2).enable_all().build()
                .expect("tunnel runtime");
            rt.block_on(async move {
                let listener = tokio::net::TcpListener::from_std(std_listener).expect("tunnel listener");
                loop {
                    let Ok((stream, peer)) = listener.accept().await else { continue };
                    let (acceptor, c) = (acceptor.clone(), c.clone());
                    tokio::spawn(async move {
                        let _ = stream.set_nodelay(true);
                        let mut tls = match tokio::time::timeout(Duration::from_secs(10), acceptor.accept(stream)).await {
                            Ok(Ok(tls)) => tls,
                            Ok(Err(e)) => {
                                c.rejected.fetch_add(1, Ordering::Relaxed);
                                tracing::warn!(error_code = "TUNNEL_HANDSHAKE_FAILED", peer = %peer,
                                               "tunnel: rejected {peer}: {e}");
                                return;
                            }
                            Err(_) => {
                                c.rejected.fetch_add(1, Ordering::Relaxed);
                                tracing::warn!(error_code = "TUNNEL_HANDSHAKE_TIMEOUT", peer = %peer,
                                               "tunnel: handshake timeout from {peer}");
                                return;
                            }
                        };
                        if let Some(first) = first_byte(&mut tls).await {
                            serve(&mut tls, first, worker_port, &c).await;
                        }
                    });
                }
            });
        })
        .map_err(|e| e.to_string())?;
    Ok(counters)
}

/// The first byte of a connection's use, after answering any pings; None when the other end closed it.
async fn first_byte<S: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin>(s: &mut S) -> Option<u8> {
    loop {
        match s.read_u8().await {
            Ok(PING) => {
                if s.write_u8(PING).await.is_err() || s.flush().await.is_err() {
                    return None;
                }
            }
            Ok(b) => return Some(b),
            Err(_) => return None,
        }
    }
}

/// The first byte says whether this is a bandwidth test (S5.2) or the worker's stream.
async fn serve<S: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin>(tls: &mut S, first: u8, worker_port: u16,
                                                                        c: &Counters) {
    if first == bulk::MAGIC {
        serve_bandwidth_test(tls, c).await;
        return;
    }
    match tokio::net::TcpStream::connect(("127.0.0.1", worker_port)).await {
        Ok(mut upstream) => {
            c.accepted.fetch_add(1, Ordering::Relaxed);
            let _ = upstream.set_nodelay(true);
            if upstream.write_all(&[first]).await.is_err() {
                return;
            }
            let _ = tokio::io::copy_bidirectional(tls, &mut upstream).await;
        }
        Err(e) => tracing::warn!(error_code = "TUNNEL_WORKER_UNREACHABLE",
                                 "tunnel: worker not reachable on loopback: {e}"),
    }
}

/// Dial out to the coordinator at `addr` (host:port) instead of listening (D-46), for networks that drop connections
/// to nodes. `SPARES` verified connections wait for the coordinator to use one; each used one is replaced at once.
/// The handshake is the same as on the listener: this end is still the TLS server and accepts only the pinned
/// coordinator certificate, so a machine in the coordinator's place gets nothing.
pub fn spawn_dial(addr: &str, device_id: &str, worker_port: u16, config: ServerConfig) -> Result<Arc<Counters>, String> {
    if addr.rsplit_once(':').is_none_or(|(h, p)| h.is_empty() || p.parse::<u16>().is_err()) {
        return Err(format!("--tunnel-dial {addr}: expected HOST:PORT"));
    }
    let counters = Arc::new(Counters::default());
    let c = counters.clone();
    let acceptor = tokio_rustls::TlsAcceptor::from(Arc::new(config));
    let (addr, hello) = (addr.to_string(), format!("IDLEMESH-DIAL/1 {device_id}\n"));
    std::thread::Builder::new()
        .name("idlemesh-tunnel".into())
        .spawn(move || {
            let rt = tokio::runtime::Builder::new_multi_thread().worker_threads(2).enable_all().build()
                .expect("tunnel runtime");
            rt.block_on(async move {
                let slots: Vec<_> = (0..SPARES)
                    .map(|n| tokio::spawn(dial_slot(n, addr.clone(), hello.clone(), acceptor.clone(), worker_port, c.clone())))
                    .collect();
                for s in slots {
                    let _ = s.await;
                }
            });
        })
        .map_err(|e| e.to_string())?;
    Ok(counters)
}

/// Keep one spare connection open for ever.
async fn dial_slot(n: usize, addr: String, hello: String, acceptor: tokio_rustls::TlsAcceptor, worker_port: u16,
                   c: Arc<Counters>) {
    let mut wait = Duration::from_secs(1);
    let mut failing = false;
    loop {
        match dial_once(&addr, &hello, &acceptor).await {
            Ok(mut tls) => {
                if n == 0 {
                    tracing::info!("tunnel: connected to the coordinator at {addr}");
                }
                failing = false;
                let since = std::time::Instant::now();
                if let Some(first) = first_byte(&mut tls).await {
                    wait = Duration::from_secs(1);
                    let c = c.clone();
                    tokio::spawn(async move { serve(&mut tls, first, worker_port, &c).await });
                    continue; // in use now: open its replacement at once
                }
                if since.elapsed() > Duration::from_secs(10) {
                    wait = Duration::from_secs(1); // it worked, then the link or the coordinator went away
                }
            }
            Err(e) => {
                c.rejected.fetch_add(1, Ordering::Relaxed);
                if n == 0 && !failing {
                    tracing::warn!(error_code = "TUNNEL_DIAL_FAILED",
                                   "tunnel: cannot connect to the coordinator at {addr}: {e}; will keep trying");
                }
                failing = true;
            }
        }
        tokio::time::sleep(wait + Duration::from_millis(137 * n as u64)).await;
        wait = (wait * 2).min(Duration::from_secs(15));
    }
}

async fn dial_once(addr: &str, hello: &str, acceptor: &tokio_rustls::TlsAcceptor)
                   -> Result<tokio_rustls::server::TlsStream<tokio::net::TcpStream>, String> {
    let limit = Duration::from_secs(10);
    let mut stream = tokio::time::timeout(limit, tokio::net::TcpStream::connect(addr)).await
        .map_err(|_| "no answer in time".to_string())?.map_err(|e| e.to_string())?;
    let _ = stream.set_nodelay(true);
    // Notice a coordinator that vanished without a word, or a connection the network dropped.
    let alive = socket2::TcpKeepalive::new().with_time(Duration::from_secs(10)).with_interval(Duration::from_secs(5));
    let _ = socket2::SockRef::from(&stream).set_tcp_keepalive(&alive);
    stream.write_all(hello.as_bytes()).await.map_err(|e| e.to_string())?;
    tokio::time::timeout(limit, acceptor.accept(stream)).await
        .map_err(|_| "TLS handshake timeout".to_string())?.map_err(|e| format!("TLS handshake: {e}"))
}

/// One bandwidth test at a time: a second is refused rather than splitting the link between two figures.
async fn serve_bandwidth_test<S: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin>(s: &mut S, c: &Counters) {
    if c.bandwidth_busy.swap(true, Ordering::SeqCst) {
        tracing::warn!(error_code = "NET_PROBE_REFUSED", "tunnel: bandwidth test refused, another one is running");
        return;
    }
    let started = std::time::Instant::now();
    match bulk::serve(s).await {
        Ok(m) => {
            c.bandwidth_tests.fetch_add(1, Ordering::Relaxed);
            tracing::info!(received_bytes = m.received, sent_bytes = m.sent,
                           duration_ms = started.elapsed().as_millis() as u64,
                           "tunnel: served a bandwidth test");
        }
        Err(e) => tracing::warn!(error_code = "NET_PROBE_FAILED", "tunnel: bandwidth test failed: {e}"),
    }
    let _ = s.shutdown().await;
    c.bandwidth_busy.store(false, Ordering::SeqCst);
}

/// Loopback-only check used to refuse exposing the plaintext worker on a network.
pub fn is_loopback_host(host: &str) -> bool {
    host == "localhost" || host.parse::<std::net::IpAddr>().is_ok_and(|ip| ip.is_loopback())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn generated_identity_builds_a_server_config() {
        let dev = generate_identity("test").unwrap();
        let coord = generate_identity("coordinator").unwrap();
        assert!(dev.cert_pem.starts_with("-----BEGIN CERTIFICATE-----"));
        assert!(server_config(&dev, &coord.cert_pem).is_ok());
    }

    #[test]
    fn pinned_verifier_accepts_only_the_pinned_certificate() {
        let provider = rustls::crypto::ring::default_provider();
        let good = cert_der(&generate_identity("a").unwrap().cert_pem).unwrap();
        let other = cert_der(&generate_identity("b").unwrap().cert_pem).unwrap();
        let v = PinnedClient::new(good.clone(), &provider);
        let now = UnixTime::now();
        assert!(v.verify_client_cert(&good, &[], now).is_ok());
        assert!(v.verify_client_cert(&other, &[], now).is_err());
        assert!(v.verify_client_cert(&good, std::slice::from_ref(&other), now).is_err());
    }

    #[test]
    fn loopback_detection() {
        assert!(is_loopback_host("127.0.0.1") && is_loopback_host("::1") && is_loopback_host("localhost"));
        assert!(!is_loopback_host("0.0.0.0") && !is_loopback_host("192.168.1.20"));
    }
}
