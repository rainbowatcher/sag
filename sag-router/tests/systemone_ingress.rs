//! Router-level integration tests for the TypeSafe System One ingress
//! (`POST /v1/systemone`).
//!
//! Covers:
//! - semantic zero-loss (at the `Value` level) passthrough: `state` /
//!   `questions` / `assets` on the way in and `answers` / `id` / probability
//!   fields on the way out are never decoded into a gateway IR; only `model`
//!   is rewritten to the target's `real_model`
//! - Bearer auth (401) and the OpenAI error envelope
//! - shape 422s (`model` / `questions`) before dispatch
//! - extractor rejections rendered as the OpenAI envelope: malformed JSON
//!   (400 `BAD_REQUEST`), oversized body (413 `PAYLOAD_TOO_LARGE`), missing or
//!   non-JSON `Content-Type` (415 `UNSUPPORTED_MEDIA_TYPE`)
//! - resolution failure envelopes: unknown model (404), provider without
//!   `apis.systemone` (502 — no translated lane exists), image pipeline (422)

use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;

use axum::{
    body::Body,
    http::{Request, StatusCode},
};
use futures_util::future::join_all;
use http_body_util::BodyExt;
use sag_config::{
    ApiConfig, ConfigHandle, GatewayAuthConfig, GatewayConfig, KeyStrategy, Pipeline,
    ProviderConfig, ProxyMode, RouteConfig, RouteTarget, Strategy,
};
use sag_router::{AppState, DispatchRuntime, build_router, test_app_state};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tower::ServiceExt;

// ── mock upstream ─────────────────────────────────────────────────

/// Spawn a one-shot TCP server. Returns `(base_url, oneshot receiver of the
/// first request bytes read before `handler` runs)`.
async fn spawn_server_capturing<F, Fut>(
    handler: F,
) -> (String, tokio::sync::oneshot::Receiver<Vec<u8>>)
where
    F: FnOnce(tokio::net::TcpStream) -> Fut + Send + 'static,
    Fut: std::future::Future<Output = ()> + Send,
{
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let (tx, rx) = tokio::sync::oneshot::channel();
    tokio::spawn(async move {
        let (mut stream, _) = listener.accept().await.unwrap();
        let mut buf = [0u8; 8192];
        let n = stream.read(&mut buf).await.unwrap_or(0);
        let _ = tx.send(buf[..n].to_vec());
        handler(stream).await;
    });
    (format!("http://{addr}"), rx)
}

async fn respond_json(stream: &mut tokio::net::TcpStream, body: &str) {
    let header = format!(
        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        body.len()
    );
    stream.write_all(header.as_bytes()).await.unwrap();
    stream.write_all(body.as_bytes()).await.unwrap();
    stream.flush().await.unwrap();
    let _ = stream.shutdown().await;
}

// ── negative-only upstream ────────────────────────────────────────

/// How long a negative upstream is watched once the response has completed.
/// This is the pre-existing 300 ms observation window, kept unchanged so a
/// *detached* (fire-and-forget) upstream attempt spawned around response time
/// still has time to run and be seen.
const NEGATIVE_WINDOW: Duration = Duration::from_millis(300);

/// Progress deadline for the positive probe's accept + request-line read.
/// Diagnostic only: it keeps a broken probe from hanging and stays well below
/// the fixture's 10 s provider timeout. It does not relax [`NEGATIVE_WINDOW`].
const PROBE_PROGRESS_DEADLINE: Duration = Duration::from_secs(3);

/// Bound on joining the aborted dispatch while cleaning up the probe.
const PROBE_CLEANUP_DEADLINE: Duration = Duration::from_secs(2);

/// Cap on the request line the probe buffers (a chat request head is shorter).
const PROBE_LINE_CAP: usize = 512;

/// A loopback listener used to prove an upstream is *never* contacted.
///
/// Unlike [`spawn_server_capturing`] nothing ever accepts, so a connection that
/// completes its TCP handshake stays queued and observable. That is strictly
/// stronger than waiting for request *bytes*: a connection opened without any
/// payload fails the test instead of looking like silence.
struct NegativeUpstream {
    addr: std::net::SocketAddr,
    listener: tokio::net::TcpListener,
}

impl NegativeUpstream {
    async fn bind() -> Self {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        Self { addr, listener }
    }

    fn base_url(&self) -> String {
        format!("http://{}", self.addr)
    }

    /// Watch for `window`, returning the accepted connection and its peer.
    /// `None` means the upstream stayed unreachable for the whole window.
    ///
    /// `accept` is cancel-safe, so the timeout drops the pending accept, not a
    /// connection that already arrived. Awaiting the timer yields to the
    /// runtime, which is what gives a detached attempt the chance to run.
    async fn stream_within(
        &self,
        window: Duration,
    ) -> Option<(tokio::net::TcpStream, std::net::SocketAddr)> {
        match tokio::time::timeout(window, self.listener.accept()).await {
            Ok(Ok(accepted)) => Some(accepted),
            Ok(Err(e)) => panic!("negative upstream {}: accept failed: {e}", self.addr),
            Err(_elapsed) => None,
        }
    }

    /// Like [`Self::stream_within`], keeping only the peer address.
    async fn contacted_within(&self, window: Duration) -> Option<std::net::SocketAddr> {
        self.stream_within(window).await.map(|(_stream, peer)| peer)
    }

    /// Assert the upstream stayed unreachable for [`NEGATIVE_WINDOW`].
    async fn assert_not_contacted(&self, context: &str) {
        if let Some(peer) = self.contacted_within(NEGATIVE_WINDOW).await {
            panic!(
                "{context}: upstream must never be contacted, but a connection from {peer} \
                 arrived within {NEGATIVE_WINDOW:?} of the response"
            );
        }
    }
}

/// Regression guard for the observation window itself, using a **real routed
/// gateway dispatch**: a connection dialled *after* the response has been
/// delivered — the shape of a detached / fire-and-forget dispatch regression —
/// must still be caught.
///
/// Phase 1 proves the quiet case on this fixture (a chat ingress for the
/// systemone-only model is a true `404 MODEL_NOT_FOUND`, listener untouched).
/// Phase 2 adds a `"*"` chat wildcard pointing at the *same* negative listener
/// and starts a valid chat request through a **second real router** only after
/// that 404 body has been fully consumed, so it is a simulated post-response
/// attempt (ordered by the test body, not by a timer) and can never be confused
/// with the 404 above.
///
/// Positive half of a scoped A/B: the negative ingress tests are the quiet half
/// (no dispatch exists, the window expires); this one dispatches for real and
/// the probe reports it.
#[tokio::test]
async fn negative_upstream_catches_a_post_response_real_dispatch() {
    let upstream = NegativeUpstream::bind().await;

    // ── phase 1: a true 404 on a systemone-only route, listener quiet ──
    let state = build_state_with_pipeline(
        &upstream.base_url(),
        "so-key",
        Upstream::SystemOne,
        Pipeline::SystemOne,
    )
    .await;
    let app = build_router(state, DispatchRuntime::default());

    let resp = app
        .oneshot(chat_request_for("so-model", "so-key"))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::NOT_FOUND);
    let json = body_json(resp).await;
    assert_eq!(json["error"]["code"], "MODEL_NOT_FOUND");

    // ── phase 2: a real gateway dispatch to the same listener ──
    // `so-model` keeps its systemone-only exact route; the `"*"` chat wildcard
    // (the only chat target) is the negative listener, so this valid chat
    // request *must* dial it. Nobody answers, so the provider dispatch stays
    // pending on the response until the cleanup below aborts it.
    let dispatch_app = build_router(
        build_state_mixed("http://127.0.0.1:1", &upstream.base_url(), "so-key", &[]).await,
        DispatchRuntime::default(),
    );
    let dispatch = tokio::spawn(async move {
        let _ = dispatch_app
            .oneshot(chat_request_for("so-model", "so-key"))
            .await;
    });

    // Observe a complete request line while the dispatch is still live. The
    // result is kept rather than asserted here so cleanup always runs.
    let observation = accept_request_line(&upstream, PROBE_PROGRESS_DEADLINE).await;

    // Bounded cleanup on both paths: abort the dispatch and join it under its
    // own cap, so a hung task can never outlive the probe.
    dispatch.abort();
    let joined = tokio::time::timeout(PROBE_CLEANUP_DEADLINE, dispatch).await;

    // Report the observation first: a cleanup problem must not mask why the
    // probe could not see a complete request line. `_stream` stays alive through
    // the cleanup above.
    let (_stream, peer, line) = observation.unwrap_or_else(|e| panic!("{e}"));
    assert!(
        peer.ip().is_loopback(),
        "the detected connection must come from the gateway over loopback: {peer}"
    );
    assert!(
        line.starts_with("POST /chat/completions "),
        "the negative listener must receive the gateway's chat dispatch: {line:?}"
    );

    let joined = joined
        .unwrap_or_else(|_| panic!("the dispatch must settle within {PROBE_CLEANUP_DEADLINE:?}"));
    assert!(
        joined.unwrap_err().is_cancelled(),
        "the dispatch must be cancelled, not completed"
    );
}

/// Accept the gateway connection within `budget`, then read one complete,
/// CRLF-terminated request line **while the dispatch is still live**.
///
/// TCP accept is not a send barrier: the handshake can complete before the
/// provider has written anything, and a single `read` may return a partial line
/// (or `Ok(0)` when the peer is torn down first). So the line is the evidence:
/// the buffer grows until CRLF with a fixed cap, and EOF / cap overflow /
/// timeout / I/O errors are reported distinctly instead of looking like an
/// empty head.
async fn accept_request_line(
    upstream: &NegativeUpstream,
    budget: Duration,
) -> Result<(tokio::net::TcpStream, std::net::SocketAddr, String), String> {
    let budget_end = tokio::time::Instant::now() + budget;
    let left = || budget_end.saturating_duration_since(tokio::time::Instant::now());

    let (mut stream, peer) = upstream
        .stream_within(left())
        .await
        .ok_or_else(|| format!("no gateway connection within {budget:?}"))?;

    let mut buf: Vec<u8> = Vec::with_capacity(PROBE_LINE_CAP);
    let mut chunk = [0u8; 128];
    loop {
        match tokio::time::timeout(left(), stream.read(&mut chunk)).await {
            Err(_elapsed) => {
                return Err(format!(
                    "timeout reading the request line within {budget:?}: {:?}",
                    String::from_utf8_lossy(&buf)
                ));
            }
            Ok(Err(e)) => return Err(format!("I/O error reading the request line: {e}")),
            Ok(Ok(0)) => {
                return Err(format!(
                    "EOF before CRLF (connection closed): {:?}",
                    String::from_utf8_lossy(&buf)
                ));
            }
            Ok(Ok(n)) => {
                buf.extend_from_slice(&chunk[..n]);
                // The line is complete as soon as CRLF appears, even though the
                // same read (or the next one) also carries headers and body.
                if let Some(crlf) = buf.windows(2).position(|w| w == b"\r\n") {
                    buf.truncate(crlf);
                    return Ok((stream, peer, String::from_utf8_lossy(&buf).to_string()));
                }
                if buf.len() > PROBE_LINE_CAP {
                    return Err(format!(
                        "request line exceeded the {PROBE_LINE_CAP}-byte cap without CRLF: {:?}",
                        String::from_utf8_lossy(&buf)
                    ));
                }
            }
        }
    }
}

/// Split a captured raw request into `(request_line, body)`.
fn split_request(bytes: &[u8]) -> (String, String) {
    let text = String::from_utf8_lossy(bytes).to_string();
    let (head, body) = text.split_once("\r\n\r\n").unwrap_or((text.as_str(), ""));
    let request_line = head.lines().next().unwrap_or_default().to_string();
    (request_line, body.to_string())
}

// ── app state wiring ─────────────────────────────────────────────

/// Which protocol node the mock provider declares.
#[derive(Clone, Copy)]
enum Upstream {
    /// `apis.systemone` — the only lane SystemOne can ever use.
    SystemOne,
    /// `apis.chat_completions` — never a SystemOne target (no translated lane).
    ChatOnly,
}

async fn build_state(base_url: &str, key: &str, upstream: Upstream) -> AppState {
    build_state_with_pipeline(base_url, key, upstream, Pipeline::Chat).await
}

async fn build_state_with_pipeline(
    base_url: &str,
    key: &str,
    upstream: Upstream,
    pipeline: Pipeline,
) -> AppState {
    let api_kind = match upstream {
        Upstream::SystemOne => sag_core::ApiKind::SystemOne,
        Upstream::ChatOnly => sag_core::ApiKind::ChatCompletions,
    };

    let mut providers = HashMap::new();
    let mut pc = ProviderConfig {
        api_keys: vec!["sk-test".into()],
        key_strategy: KeyStrategy::FillFirst,
        proxy_mode: ProxyMode::default(),
        timeout_secs: 10,
        anthropic_cache_control: false,
        ..ProviderConfig::default()
    };
    pc.apis.insert(
        api_kind,
        ApiConfig {
            base_url: base_url.to_string(),
            ..ApiConfig::default()
        },
    );
    providers.insert("so-up".to_string(), pc);

    let config = GatewayConfig {
        gateway_auth: Some(GatewayAuthConfig {
            api_keys: vec![key.to_string()],
        }),
        providers,
        routes: vec![RouteConfig {
            session_ttl_secs: None,
            session_max_entries: None,
            model_name: "so-model".into(),
            api_endpoint: (pipeline == Pipeline::Image).then(|| "/images/generations".to_string()),
            pipeline,
            retries: None,
            timeout_secs: None,
            strategy: Strategy::FillFirst,
            targets: vec![RouteTarget {
                extra: HashMap::new(),
                retries: None,
                timeout_secs: None,
                provider: "so-up".into(),
                real_model: Some("so-real".into()),
                priority: 1,
                capabilities: None,
            }],
        }],
        ..sag_config::gateway_config_base!()
    };
    let handle = ConfigHandle::from_config(config);
    let mut registry: HashMap<String, Arc<dyn sag_providers::LlmProvider>> = HashMap::new();
    let cfg_read = handle.read().await;
    for (pname, pc) in cfg_read.providers.iter() {
        let provider = sag_providers::create_provider(pname.clone(), pc).unwrap();
        registry.insert(pname.clone(), provider);
    }
    drop(cfg_read);
    test_app_state(handle, Arc::new(tokio::sync::RwLock::new(registry))).await
}

fn systemone_request(body: &str, key: &str) -> Request<Body> {
    Request::builder()
        .method("POST")
        .uri("/v1/systemone")
        .header("Authorization", format!("Bearer {key}"))
        .header("content-type", "application/json")
        .body(Body::from(body.to_string()))
        .unwrap()
}

async fn body_json(resp: axum::response::Response) -> serde_json::Value {
    let bytes = resp.into_body().collect().await.unwrap().to_bytes();
    serde_json::from_slice(&bytes).unwrap()
}

// ── semantic zero-loss passthrough ───────────────────────────────

/// The original wire body, with fields the gateway has no DTO for (unknown
/// question kind, unknown top-level field, assets) to prove nothing is
/// dropped or rejected.
const REQUEST_BODY: &str = r#"{
    "model": "so-model",
    "state": {"user": "u-1", "history": [{"role": "user", "text": "hi"}]},
    "questions": {
        "sentiment": {"type": "choice", "criteria": ["pos", "neg"]},
        "relevance": {"type": "noul", "instructions": "Is this relevant?"},
        "rating": {"type": "score", "criteria": {"min": 0, "max": 10}},
        "box": {"type": "future_kind", "criteria": {"anything": [1, 2]}}
    },
    "assets": {"img": {"type": "image", "format": "png", "data_base64": "AAA"}},
    "x_vendor_hint": {"nested": [1, 2, 3]}
}"#;

/// Upstream answer payload: `id` plus every answer flavour and its
/// probability fields.
const UPSTREAM_BODY: &str = r#"{
    "id": "so_resp_1",
    "model": "so-real",
    "answers": {
        "sentiment": {"type": "choice", "choice": "pos", "confidence": 0.93,
                      "probabilities": {"pos": 0.93, "neg": 0.07}},
        "relevance": {"type": "noul", "noul": 0.81},
        "rating": {"type": "score", "score": 7, "legend": {"0": "bad", "10": "good"},
                   "confidence": 0.6, "probabilities": {"7": 0.6}},
        "box": {"type": "box", "box": {"x0": 0.1, "y0": 0.2, "x1": 0.3, "y1": 0.4}}
    },
    "usage": {"input_tokens": 41, "output_tokens": 7}
}"#;

#[tokio::test]
async fn systemone_ingress_round_trips_with_semantic_zero_loss() {
    let expected = UPSTREAM_BODY.to_string();
    let (base_url, req_rx) = spawn_server_capturing(move |mut stream| {
        let expected = expected.clone();
        async move {
            respond_json(&mut stream, &expected).await;
        }
    })
    .await;

    let state = build_state(&base_url, "so-key", Upstream::SystemOne).await;
    let app = build_router(state, DispatchRuntime::default());

    let resp = app
        .oneshot(systemone_request(REQUEST_BODY, "so-key"))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);

    // ── upstream request: fixed protocol path + `model` rewritten only ──
    let req = req_rx.await.expect("request bytes");
    let (request_line, req_body) = split_request(&req);
    assert!(
        request_line.starts_with("POST /systemone "),
        "upstream path must be the fixed SystemOne protocol path: {request_line}"
    );
    let sent: serde_json::Value = serde_json::from_str(&req_body).expect("upstream body is JSON");
    let original: serde_json::Value = serde_json::from_str(REQUEST_BODY).unwrap();
    assert_eq!(
        sent["model"], "so-real",
        "model must be rewritten to the target's real_model"
    );
    for field in ["state", "questions", "assets", "x_vendor_hint"] {
        assert_eq!(
            sent[field], original[field],
            "`{field}` must reach the upstream with semantic zero loss"
        );
    }
    assert_eq!(
        sent.as_object().map(|o| o.len()),
        original.as_object().map(|o| o.len()),
        "no field may be added or dropped on the way in"
    );

    // ── response: semantic zero-loss passthrough ──
    let json = body_json(resp).await;
    let upstream: serde_json::Value = serde_json::from_str(UPSTREAM_BODY).unwrap();
    assert_eq!(
        json, upstream,
        "the upstream SystemOne body must be forwarded with semantic zero loss"
    );
    // Spot-checks for the fields a decode → encode round-trip used to drop.
    assert_eq!(json["id"], "so_resp_1");
    assert_eq!(json["answers"]["sentiment"]["probabilities"]["pos"], 0.93);
    assert_eq!(json["answers"]["relevance"]["noul"], 0.81);
    assert_eq!(json["answers"]["rating"]["legend"]["10"], "good");
    assert_eq!(json["answers"]["box"]["box"]["x1"], 0.3);
}

/// Handler-path zero-loss for the shapes that a typed DTO would erase: every
/// `state` form the spec allows (string / object / array / number / null),
/// explicit `null` on optional fields, plus an explicit `null` question.
/// None of these may be dropped, coerced or rejected on the way upstream.
const STRING_STATE_BODY: &str = r#"{
    "model": "so-model",
    "state": "plain-string-state",
    "questions": {"rate": {"type": "score", "criteria": {"min": 0, "max": 5}}},
    "instructions": null,
    "assets": null
}"#;
const OBJECT_STATE_BODY: &str = r#"{
    "model": "so-model",
    "state": {"user": "u-1", "nested": null},
    "questions": {},
    "instructions": null,
    "assets": null
}"#;
const ARRAY_STATE_BODY: &str = r#"{
    "model": "so-model",
    "state": [1, "two", null, {"four": 4}],
    "questions": {"q": {"type": null}},
    "instructions": null,
    "assets": null
}"#;
const NUMBER_STATE_BODY: &str = r#"{
    "model": "so-model",
    "state": 42.5,
    "questions": {"q": {"type": "choice"}},
    "instructions": null,
    "assets": null
}"#;
const NULL_STATE_BODY: &str = r#"{
    "model": "so-model",
    "state": null,
    "questions": {"q": {"type": "choice"}},
    "instructions": null,
    "assets": null
}"#;

#[tokio::test]
async fn systemone_ingress_keeps_state_shapes_and_explicit_nulls() {
    for body in [
        STRING_STATE_BODY,
        OBJECT_STATE_BODY,
        ARRAY_STATE_BODY,
        NUMBER_STATE_BODY,
        NULL_STATE_BODY,
    ] {
        let expected = UPSTREAM_BODY.to_string();
        let (base_url, req_rx) = spawn_server_capturing(move |mut stream| {
            let expected = expected.clone();
            async move {
                respond_json(&mut stream, &expected).await;
            }
        })
        .await;

        let state = build_state(&base_url, "so-key", Upstream::SystemOne).await;
        let app = build_router(state, DispatchRuntime::default());

        let resp = app
            .oneshot(systemone_request(body, "so-key"))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK, "body={body}");

        let req = req_rx.await.expect("request bytes");
        let (_, req_body) = split_request(&req);
        let sent: serde_json::Value = serde_json::from_str(&req_body).expect("upstream JSON");
        let original: serde_json::Value = serde_json::from_str(body).unwrap();

        assert_eq!(
            sent.as_object().map(|o| o.len()),
            original.as_object().map(|o| o.len()),
            "no field may be added or dropped for body={body}"
        );
        // Field-by-field on the upstream request: explicit `null` must survive
        // as `Value::Null`, not disappear as `Option::None`.
        for (field, value) in original.as_object().expect("original is an object") {
            if field == "model" {
                assert_eq!(sent[field], "so-real", "model is the only rewrite");
                continue;
            }
            assert_eq!(
                &sent[field], value,
                "`{field}` must keep its exact Value for body={body}"
            );
        }
        assert!(
            sent.get("instructions").is_some_and(|v| v.is_null()),
            "explicit `instructions: null` must reach the upstream: {sent}"
        );
        assert!(
            sent.get("assets").is_some_and(|v| v.is_null()),
            "explicit `assets: null` must reach the upstream: {sent}"
        );
    }
}

// ── auth ──────────────────────────────────────────────────────────

#[tokio::test]
async fn systemone_ingress_requires_bearer_token() {
    // Dead upstream: auth must reject before any dispatch.
    let state = build_state("http://127.0.0.1:1", "so-key", Upstream::SystemOne).await;
    let app = build_router(state, DispatchRuntime::default());

    let resp = app
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/v1/systemone")
                .header("content-type", "application/json")
                .body(Body::from(REQUEST_BODY))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
    let json = body_json(resp).await;
    assert_eq!(json["error"]["code"], "UNAUTHORIZED");
    assert!(
        json.get("type").is_none(),
        "must be the OpenAI envelope: {json}"
    );
}

// ── shape 422s ────────────────────────────────────────────────────

#[tokio::test]
async fn systemone_ingress_shape_errors_are_422_before_dispatch() {
    // Dead upstream: a 422 (not a 502) also proves nothing was dispatched.
    let state = build_state("http://127.0.0.1:1", "so-key", Upstream::SystemOne).await;
    let app = build_router(state, DispatchRuntime::default());

    for (body, needle) in [
        (r#"{"questions":{"a":{"type":"noul"}}}"#, "`model`"),
        (
            r#"{"model":123,"questions":{"a":{"type":"noul"}}}"#,
            "`model`",
        ),
        (
            r#"{"model":null,"questions":{"a":{"type":"noul"}}}"#,
            "`model`",
        ),
        (r#"{"model":"so-model"}"#, "`questions`"),
        (r#"{"model":"so-model","questions":[]}"#, "`questions`"),
        (r#"{"model":"so-model","questions":"nope"}"#, "`questions`"),
        (r#"[]"#, "JSON object"),
    ] {
        let resp = app
            .clone()
            .oneshot(systemone_request(body, "so-key"))
            .await
            .unwrap();
        assert_eq!(
            resp.status(),
            StatusCode::UNPROCESSABLE_ENTITY,
            "body={body}"
        );
        let json = body_json(resp).await;
        assert_eq!(json["error"]["code"], "UNPROCESSABLE_ENTITY", "body={body}");
        let message = json["error"]["message"].as_str().unwrap_or_default();
        assert!(
            message.contains(needle),
            "message must name the offending field ({needle}): {message}"
        );
        assert!(
            json.get("type").is_none(),
            "must be the OpenAI envelope: {json}"
        );
    }
}

#[tokio::test]
async fn systemone_ingress_malformed_json_is_400() {
    let state = build_state("http://127.0.0.1:1", "so-key", Upstream::SystemOne).await;
    let app = build_router(state, DispatchRuntime::default());

    let resp = app
        .oneshot(systemone_request("{ not valid json", "so-key"))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
    // Extractor rejections must be re-rendered into the OpenAI envelope, not
    // forwarded as axum's plain-text body.
    let json = body_json(resp).await;
    assert_eq!(json["error"]["code"], "BAD_REQUEST", "{json}");
    assert!(
        json["error"]["message"]
            .as_str()
            .is_some_and(|m| !m.is_empty()),
        "the rejection text must be carried in the envelope: {json}"
    );
    assert!(
        json.get("type").is_none(),
        "must be the OpenAI envelope: {json}"
    );
}

#[tokio::test]
async fn systemone_ingress_oversized_body_is_413_envelope() {
    let state = build_state("http://127.0.0.1:1", "so-key", Upstream::SystemOne).await;
    let app = build_router(state, DispatchRuntime::default());

    let oversized = format!(
        r#"{{"model":"so-model","questions":{{}},"state":"{}"}}"#,
        "x".repeat(sag_router::DEFAULT_MAX_REQUEST_BODY_BYTES + 1)
    );
    let resp = app
        .oneshot(systemone_request(&oversized, "so-key"))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::PAYLOAD_TOO_LARGE);
    let json = body_json(resp).await;
    assert_eq!(json["error"]["code"], "PAYLOAD_TOO_LARGE", "{json}");
    assert!(
        json["error"]["message"]
            .as_str()
            .is_some_and(|m| !m.is_empty()),
        "the rejection text must be carried in the envelope: {json}"
    );
    assert!(
        json.get("type").is_none(),
        "must be the OpenAI envelope: {json}"
    );
}

#[tokio::test]
async fn systemone_ingress_missing_or_wrong_content_type_is_415_envelope() {
    let state = build_state("http://127.0.0.1:1", "so-key", Upstream::SystemOne).await;
    let app = build_router(state, DispatchRuntime::default());

    // `None` = the header is absent, `Some(_)` = a non-JSON media type.
    for content_type in [None, Some("text/plain")] {
        let mut builder = Request::builder()
            .method("POST")
            .uri("/v1/systemone")
            .header("Authorization", "Bearer so-key");
        if let Some(content_type) = content_type {
            builder = builder.header("content-type", content_type);
        }
        let resp = app
            .clone()
            .oneshot(builder.body(Body::from(REQUEST_BODY)).unwrap())
            .await
            .unwrap();
        assert_eq!(
            resp.status(),
            StatusCode::UNSUPPORTED_MEDIA_TYPE,
            "content-type={content_type:?}"
        );
        let json = body_json(resp).await;
        assert_eq!(
            json["error"]["code"], "UNSUPPORTED_MEDIA_TYPE",
            "content-type={content_type:?}: {json}"
        );
        assert!(
            json["error"]["message"]
                .as_str()
                .is_some_and(|m| !m.is_empty()),
            "the rejection text must be carried in the envelope: {json}"
        );
        assert!(
            json.get("type").is_none(),
            "must be the OpenAI envelope: {json}"
        );
    }
}

// ── resolution failure envelopes ──────────────────────────────────

#[tokio::test]
async fn systemone_ingress_unknown_model_is_404() {
    let state = build_state("http://127.0.0.1:1", "so-key", Upstream::SystemOne).await;
    let app = build_router(state, DispatchRuntime::default());

    let resp = app
        .oneshot(systemone_request(
            r#"{"model":"missing","state":"s","questions":{"a":{"type":"noul"}}}"#,
            "so-key",
        ))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::NOT_FOUND);
    let json = body_json(resp).await;
    assert_eq!(json["error"]["code"], "MODEL_NOT_FOUND");
    assert!(
        json.get("type").is_none(),
        "must be the OpenAI envelope: {json}"
    );
}

#[tokio::test]
async fn systemone_ingress_provider_without_the_api_node_is_filtered() {
    // SystemOne has no translated lane: a provider declaring only
    // `apis.chat_completions` can never serve it, so the target is dropped and
    // the failure names the missing capability instead of the generic
    // "disabled provider" wording.
    let state = build_state("http://127.0.0.1:1", "so-key", Upstream::ChatOnly).await;
    let app = build_router(state, DispatchRuntime::default());

    let resp = app
        .oneshot(systemone_request(REQUEST_BODY, "so-key"))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::BAD_GATEWAY);
    let json = body_json(resp).await;
    assert_eq!(json["error"]["code"], "ALL_PROVIDERS_EXHAUSTED");
    let message = json["error"]["message"].as_str().unwrap_or_default();
    assert!(
        message.contains("lacks capability systemone") && message.contains("so-up/so-real"),
        "the failure must name the filtered target: {message}"
    );
}

#[tokio::test]
async fn systemone_ingress_on_image_route_is_422() {
    let state = build_state_with_pipeline(
        "http://127.0.0.1:1",
        "so-key",
        Upstream::SystemOne,
        Pipeline::Image,
    )
    .await;
    let app = build_router(state, DispatchRuntime::default());

    let resp = app
        .oneshot(systemone_request(REQUEST_BODY, "so-key"))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::UNPROCESSABLE_ENTITY);
    let json = body_json(resp).await;
    assert_eq!(json["error"]["code"], "UNPROCESSABLE_ENTITY");
    assert!(
        json["error"]["message"]
            .as_str()
            .unwrap_or_default()
            .contains("not supported on /v1/systemone"),
        "{json}"
    );
}

// ── /v1/models advertisement ──────────────────────────────────────

#[tokio::test]
async fn models_list_advertises_systemone_ingress() {
    // The `ingress_protocols` union is derived from `ApiKind::protocols()`,
    // so a new protocol key shows up without touching the handler.
    let state = build_state("http://127.0.0.1:1", "so-key", Upstream::SystemOne).await;
    let app = build_router(state, DispatchRuntime::default());

    let resp = app
        .oneshot(
            Request::builder()
                .uri("/v1/models")
                .header("Authorization", "Bearer so-key")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let json = body_json(resp).await;
    let model = json["data"]
        .as_array()
        .and_then(|d| d.iter().find(|m| m["id"] == "so-model"))
        .expect("route must be listed");
    let protocols: Vec<&str> = model["ingress_protocols"]
        .as_array()
        .expect("ingress_protocols array")
        .iter()
        .filter_map(|p| p.as_str())
        .collect();
    assert_eq!(
        protocols,
        vec!["systemone"],
        "the apis.systemone node must surface in ingress_protocols"
    );
}

// ── explicit `pipeline = "systemone"` routes ──────────────────────

/// Chat-family requests for a model that only exists as an explicit
/// `pipeline = "systemone"` route must fail **without touching upstream**.
#[tokio::test]
async fn explicit_systemone_route_rejects_chat_family_ingress_without_upstream_call() {
    // One negative-only upstream per ingress, kept alive past its response so
    // all three can be watched at once further down.
    let mut watched: Vec<(&str, NegativeUpstream)> = Vec::new();

    for (uri, body) in [
        (
            "/v1/chat/completions",
            r#"{"model":"so-model","messages":[{"role":"user","content":"hi"}]}"#,
        ),
        ("/v1/responses", r#"{"model":"so-model","input":"hi"}"#),
        (
            "/v1/messages",
            r#"{"model":"so-model","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}"#,
        ),
    ] {
        // Negative-only upstream: nothing accepts, so a connection attempt
        // shows up in this listener's accept queue, watched after the response.
        let upstream = NegativeUpstream::bind().await;

        let state = build_state_with_pipeline(
            &upstream.base_url(),
            "so-key",
            Upstream::SystemOne,
            Pipeline::SystemOne,
        )
        .await;
        let app = build_router(state, DispatchRuntime::default());

        let resp = app
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri(uri)
                    .header("Authorization", "Bearer so-key")
                    .header("content-type", "application/json")
                    .body(Body::from(body))
                    .unwrap(),
            )
            .await
            .unwrap();

        assert!(
            resp.status().is_client_error(),
            "{uri}: a systemone-only model must not be served, got {}",
            resp.status()
        );
        let json = body_json(resp).await;
        // Chat / Responses use the OpenAI envelope (`MODEL_NOT_FOUND`); the
        // Anthropic ingress re-renders the same 404 as `{"type":"error"}`.
        let code = json["error"]["code"]
            .as_str()
            .unwrap_or_default()
            .to_string();
        let anthropic_type = json["error"]["type"]
            .as_str()
            .unwrap_or_default()
            .to_string();
        assert!(
            code == "MODEL_NOT_FOUND" || anthropic_type == "not_found_error",
            "{uri}: unexpected error envelope {json}"
        );
        // The response body is fully consumed above; the upstream stays alive
        // for the shared window below.
        watched.push((uri, upstream));
    }

    // One shared 300 ms window: `join_all` polls every watcher concurrently, so
    // the three windows overlap instead of stacking (the old code paid
    // 3 × 300 ms serially). Each watcher starts after *all* three response
    // bodies were consumed, so no case gets less than the window it had before,
    // and a detached attempt spawned around response time still has its full
    // window.
    join_all(watched.into_iter().map(|(uri, upstream)| async move {
        upstream.assert_not_contacted(uri).await;
    }))
    .await;
}

/// A real request on `/v1/systemone` against an explicit
/// `pipeline = "systemone"` route reaches the upstream with the target's
/// `real_model` and the protocol path.
#[tokio::test]
async fn explicit_systemone_route_serves_systemone_ingress() {
    let expected = UPSTREAM_BODY.to_string();
    let (base_url, req_rx) = spawn_server_capturing(move |mut stream| {
        let expected = expected.clone();
        async move {
            respond_json(&mut stream, &expected).await;
        }
    })
    .await;

    let state = build_state_with_pipeline(
        &base_url,
        "so-key",
        Upstream::SystemOne,
        Pipeline::SystemOne,
    )
    .await;
    let app = build_router(state, DispatchRuntime::default());

    let resp = app
        .oneshot(systemone_request(REQUEST_BODY, "so-key"))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);

    let req = req_rx.await.expect("upstream must be contacted");
    let (request_line, req_body) = split_request(&req);
    assert!(
        request_line.starts_with("POST /systemone "),
        "upstream path must be the SystemOne protocol path: {request_line}"
    );
    let sent: serde_json::Value = serde_json::from_str(&req_body).unwrap();
    assert_eq!(
        sent["model"], "so-real",
        "the target's real_model must reach the upstream"
    );

    let json = body_json(resp).await;
    let upstream: serde_json::Value = serde_json::from_str(UPSTREAM_BODY).unwrap();
    assert_eq!(json, upstream);
}

/// `/v1/models` advertisement: an explicit systemone route advertises only
/// `systemone`, while the legacy chat route keeps the provider union.
#[tokio::test]
async fn explicit_systemone_route_advertises_only_systemone() {
    let state = build_state_with_pipeline(
        "http://127.0.0.1:1",
        "so-key",
        Upstream::SystemOne,
        Pipeline::SystemOne,
    )
    .await;
    let app = build_router(state, DispatchRuntime::default());

    let resp = app
        .oneshot(
            Request::builder()
                .uri("/v1/models")
                .header("Authorization", "Bearer so-key")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let json = body_json(resp).await;
    let model = json["data"]
        .as_array()
        .and_then(|d| d.iter().find(|m| m["id"] == "so-model"))
        .expect("route must be listed");
    let protocols: Vec<&str> = model["ingress_protocols"]
        .as_array()
        .expect("ingress_protocols array")
        .iter()
        .filter_map(|p| p.as_str())
        .collect();
    assert_eq!(
        protocols,
        vec!["systemone"],
        "an explicit systemone route must not advertise chat protocols"
    );
}

// ── 0012: explicit systemone route + `*` chat fallback ───────────

fn provider_with_apis(base_url: &str, kinds: &[sag_core::ApiKind]) -> ProviderConfig {
    let mut pc = ProviderConfig {
        api_keys: vec!["sk-test".into()],
        key_strategy: KeyStrategy::FillFirst,
        proxy_mode: ProxyMode::default(),
        timeout_secs: 10,
        anthropic_cache_control: false,
        ..ProviderConfig::default()
    };
    for kind in kinds {
        pc.apis.insert(
            *kind,
            ApiConfig {
                base_url: base_url.to_string(),
                ..ApiConfig::default()
            },
        );
    }
    pc
}

/// Mixed config — the upgrade path that used to 404 forever: one exact
/// `pipeline = "systemone"` route plus a `"*"` chat fallback, each on its
/// own (one-shot) upstream. `so_extra_kinds` adds protocol nodes to the
/// systemone provider without changing the routes.
async fn build_state_mixed(
    systemone_base_url: &str,
    chat_base_url: &str,
    key: &str,
    so_extra_kinds: &[sag_core::ApiKind],
) -> AppState {
    let mut so_kinds = vec![sag_core::ApiKind::SystemOne];
    so_kinds.extend_from_slice(so_extra_kinds);
    let mut providers = HashMap::new();
    providers.insert(
        "so-up".to_string(),
        provider_with_apis(systemone_base_url, &so_kinds),
    );
    providers.insert(
        "chat-up".to_string(),
        provider_with_apis(chat_base_url, &[sag_core::ApiKind::ChatCompletions]),
    );

    let target = |provider: &str, real_model: &str| RouteTarget {
        extra: HashMap::new(),
        retries: Some(0),
        timeout_secs: None,
        provider: provider.into(),
        real_model: Some(real_model.into()),
        priority: 1,
        capabilities: None,
    };
    let route = |model_name: &str, pipeline: Pipeline, t: RouteTarget| RouteConfig {
        session_ttl_secs: None,
        session_max_entries: None,
        model_name: model_name.into(),
        api_endpoint: None,
        pipeline,
        retries: Some(0),
        timeout_secs: None,
        strategy: Strategy::FillFirst,
        targets: vec![t],
    };

    let config = GatewayConfig {
        gateway_auth: Some(GatewayAuthConfig {
            api_keys: vec![key.to_string()],
        }),
        providers,
        routes: vec![
            route("so-model", Pipeline::SystemOne, target("so-up", "so-real")),
            route("*", Pipeline::Chat, target("chat-up", "chat-real")),
        ],
        ..sag_config::gateway_config_base!()
    };
    let handle = ConfigHandle::from_config(config);
    let mut registry: HashMap<String, Arc<dyn sag_providers::LlmProvider>> = HashMap::new();
    let cfg_read = handle.read().await;
    for (pname, pc) in cfg_read.providers.iter() {
        let provider = sag_providers::create_provider(pname.clone(), pc).unwrap();
        registry.insert(pname.clone(), provider);
    }
    drop(cfg_read);
    test_app_state(handle, Arc::new(tokio::sync::RwLock::new(registry))).await
}

const CHAT_UPSTREAM_BODY: &str = r#"{
    "id": "chatcmpl-wildcard",
    "object": "chat.completion",
    "created": 1700000000,
    "model": "chat-real",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "from wildcard"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}
}"#;

fn chat_request_for(model: &str, key: &str) -> Request<Body> {
    Request::builder()
        .method("POST")
        .uri("/v1/chat/completions")
        .header("Authorization", format!("Bearer {key}"))
        .header("content-type", "application/json")
        .body(Body::from(format!(
            r#"{{"model":"{model}","messages":[{{"role":"user","content":"hi"}}]}}"#
        )))
        .unwrap()
}

/// A chat-family request for the systemone-owned model name must be served
/// by the `"*"` chat route — 200, real upstream call, no 404 / no-route log.
#[tokio::test]
async fn chat_ingress_uses_the_wildcard_when_the_exact_route_is_systemone() {
    let chat_body = CHAT_UPSTREAM_BODY.to_string();
    let (chat_url, chat_rx) = spawn_server_capturing(move |mut stream| {
        let chat_body = chat_body.clone();
        async move {
            respond_json(&mut stream, &chat_body).await;
        }
    })
    .await;

    // Negative-only upstream for the systemone route: never accepted, so a
    // connection would stay queued in the accept queue.
    let so_upstream = NegativeUpstream::bind().await;
    let so_url = so_upstream.base_url();

    let state = build_state_mixed(&so_url, &chat_url, "so-key", &[]).await;
    let app = build_router(state, DispatchRuntime::default());
    let resp = app
        .oneshot(chat_request_for("so-model", "so-key"))
        .await
        .unwrap();
    let status = resp.status();
    let bytes = resp.into_body().collect().await.unwrap().to_bytes();
    assert_eq!(
        status,
        StatusCode::OK,
        "chat fallback must serve the model: {}",
        String::from_utf8_lossy(&bytes)
    );
    let json: serde_json::Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(json["choices"][0]["message"]["content"], "from wildcard");

    let (request_line, req_body) = split_request(&chat_rx.await.expect("chat upstream contacted"));
    assert!(
        request_line.starts_with("POST /chat/completions "),
        "chat upstream path: {request_line}"
    );
    let sent: serde_json::Value = serde_json::from_str(&req_body).unwrap();
    assert_eq!(
        sent["model"], "chat-real",
        "the wildcard target's real_model must be used"
    );
    so_upstream
        .assert_not_contacted("chat ingress must not reach the systemone upstream")
        .await;
}

/// `/v1/systemone` still wins the exact systemone route even when the chat
/// wildcard is present — the fallback is one-way.
#[tokio::test]
async fn systemone_ingress_wins_the_exact_route_with_a_wildcard_present() {
    let expected = UPSTREAM_BODY.to_string();
    let (so_url, so_rx) = spawn_server_capturing(move |mut stream| {
        let expected = expected.clone();
        async move {
            respond_json(&mut stream, &expected).await;
        }
    })
    .await;

    // Negative-only upstream for the chat wildcard: never accepted, so a
    // connection would stay queued in the accept queue.
    let chat_upstream = NegativeUpstream::bind().await;
    let chat_url = chat_upstream.base_url();

    let state = build_state_mixed(&so_url, &chat_url, "so-key", &[]).await;
    let app = build_router(state, DispatchRuntime::default());
    let resp = app
        .oneshot(systemone_request(REQUEST_BODY, "so-key"))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);

    let (request_line, req_body) =
        split_request(&so_rx.await.expect("systemone upstream contacted"));
    assert!(
        request_line.starts_with("POST /systemone "),
        "systemone upstream path: {request_line}"
    );
    let sent: serde_json::Value = serde_json::from_str(&req_body).unwrap();
    assert_eq!(sent["model"], "so-real");
    let json = body_json(resp).await;
    assert_eq!(
        json,
        serde_json::from_str::<serde_json::Value>(UPSTREAM_BODY).unwrap()
    );
    chat_upstream
        .assert_not_contacted("/v1/systemone must not reach the chat upstream")
        .await;
}

/// `/v1/models` must not claim the model is systemone-only when a chat
/// wildcard genuinely serves it on chat-family ingresses.
#[tokio::test]
async fn models_list_advertises_chat_and_systemone_for_the_mixed_config() {
    let state = build_state_mixed("http://127.0.0.1:1", "http://127.0.0.1:1", "so-key", &[]).await;
    let app = build_router(state, DispatchRuntime::default());
    let resp = app
        .oneshot(
            Request::builder()
                .uri("/v1/models")
                .header("Authorization", "Bearer so-key")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let json = body_json(resp).await;
    let data = json["data"].as_array().expect("data array");
    let protocols_of = |id: &str| -> Vec<&str> {
        data.iter()
            .find(|m| m["id"] == id)
            .unwrap_or_else(|| panic!("{id} must be listed"))["ingress_protocols"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(|p| p.as_str())
            .collect()
    };
    assert_eq!(
        protocols_of("so-model"),
        vec!["chat_completions", "systemone"]
    );
    assert_eq!(protocols_of("*"), vec!["chat_completions"]);
}

/// With no wildcard at all the 404 stays, but all three chat-family
/// ingresses now say the model is unavailable on this endpoint instead of
/// implying the name is unknown.
#[tokio::test]
async fn systemone_only_model_reports_endpoint_unavailability_to_chat_ingresses() {
    for (uri, body) in [
        (
            "/v1/chat/completions",
            r#"{"model":"so-model","messages":[{"role":"user","content":"hi"}]}"#,
        ),
        ("/v1/responses", r#"{"model":"so-model","input":"hi"}"#),
        (
            "/v1/messages",
            r#"{"model":"so-model","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}"#,
        ),
    ] {
        let state = build_state_with_pipeline(
            "http://127.0.0.1:1",
            "so-key",
            Upstream::SystemOne,
            Pipeline::SystemOne,
        )
        .await;
        let app = build_router(state, DispatchRuntime::default());
        let resp = app
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri(uri)
                    .header("Authorization", "Bearer so-key")
                    .header("content-type", "application/json")
                    .body(Body::from(body))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::NOT_FOUND, "{uri}");
        let json = body_json(resp).await;
        let message = json["error"]["message"].as_str().unwrap_or_default();
        assert!(
            message.contains("not available on this endpoint") && message.contains("so-model"),
            "{uri}: unhelpful no-route message: {json}"
        );
        let code = json["error"]["code"].as_str().unwrap_or_default();
        let anthropic_type = json["error"]["type"].as_str().unwrap_or_default();
        assert!(
            code == "MODEL_NOT_FOUND" || anthropic_type == "not_found_error",
            "{uri}: unexpected error envelope {json}"
        );
    }
}

/// The `/v1/responses` stateful pre-check must judge the route that will
/// actually serve the request. The exact systemone route's provider declares
/// `apis.responses` (old identity lookup ⇒ Allow), but the `"*"` chat
/// fallback is translated — stateful fields must still be rejected with 422
/// instead of being silently dropped into a Chat `extra` field.
#[tokio::test]
async fn responses_stateful_precheck_uses_the_wildcard_route() {
    let state = build_state_mixed(
        "http://127.0.0.1:1",
        "http://127.0.0.1:1",
        "so-key",
        &[sag_core::ApiKind::Responses],
    )
    .await;
    let app = build_router(state, DispatchRuntime::default());
    let resp = app
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/v1/responses")
                .header("Authorization", "Bearer so-key")
                .header("content-type", "application/json")
                .body(Body::from(
                    r#"{"model":"so-model","input":"hi","previous_response_id":"resp_abc"}"#,
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::UNPROCESSABLE_ENTITY);
    let json = body_json(resp).await;
    assert_eq!(json["error"]["code"], "UNPROCESSABLE_ENTITY");
    let message = json["error"]["message"].as_str().unwrap_or_default();
    assert!(
        message.contains("previous_response_id") && message.contains("not supported"),
        "stateful fields must be rejected for the translated wildcard: {message}"
    );
}
