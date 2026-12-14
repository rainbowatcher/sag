//! Live per-route in-flight counters over SSE.
//!
//! - `GET /api/inflight` — `text/event-stream` of [`InFlightSnapshot`]s.
//!
//! Mounted under `/api` by [`crate::admin::build_admin_routes`], so it is
//! auth-protected by the `gateway_auth` middleware exactly like the other
//! `/api/*` routes.
//!
//! The stream is **snapshot-only**: `InFlightRegistry` publishes a full
//! immutable snapshot through a `watch` channel on every acquire/release
//! (bursts are coalesced, so no per-request frames), which means
//!
//! - the first frame after connecting is the current state — a reconnecting
//!   client is healed without a separate "full state" request;
//! - every later frame is again the whole state, so a dropped frame can never
//!   desynchronise the consumer;
//! - the endpoint itself neither counts nor holds an in-flight slot: dropping
//!   the response body (client disconnect) touches no counter.
//!
//! ## Draining
//!
//! This is an *unbounded observation* stream, so it can never be allowed to
//! outlive the server: it would otherwise keep `axum::serve`'s graceful
//! shutdown waiting for a connection whose only terminator — the registry's
//! `watch::Sender`, owned by `AppState` / the router itself — cannot be
//! dropped until the server future completes (a circular wait).
//!
//! The gateway therefore injects an optional [`InflightDrain`] request
//! extension on the same signal that starts `axum::serve`'s graceful
//! shutdown (see `sag-gateway/src/main.rs`'s serve adapter). When it flips,
//! the stream EOFs immediately — including a stream that is first polled
//! *after* the signal. Model responses are deliberately **not** covered by
//! this handle: they run to completion. Without the extension the historical
//! behaviour (end when the registry is dropped) is unchanged.

use std::convert::Infallible;
use std::time::Duration;

use axum::Extension;
use axum::extract::State;
use axum::http::{HeaderValue, header};
use axum::response::sse::{Event, Sse};
use axum::response::{IntoResponse, Response};
use futures_util::stream::{self, Stream};
use sag_state::{AppState, InFlightSnapshot};
use tokio::sync::watch;

/// SSE event name of a snapshot frame (the UI listens for `inflight`).
pub const INFLIGHT_EVENT: &str = "inflight";

/// Idle heartbeat period: a `: ping` comment every 15 s keeps an otherwise
/// silent stream alive through proxies and gives the client a liveness tick.
pub const HEARTBEAT_INTERVAL: Duration = Duration::from_secs(15);

/// `GET /api/inflight`
///
/// Responds with an SSE stream that emits one `event: inflight` frame per
/// published snapshot (JSON `{"seq","total","routes":[{"model_name","count"}]}`),
/// starting with the snapshot current at connect time, plus a `: ping`
/// comment whenever the registry stays quiet for [`HEARTBEAT_INTERVAL`].
///
/// This stays a one-argument handler on purpose: it is public API, so existing
/// direct calls must keep compiling. The admin router instead routes to
/// [`stream_inflight_draining`], which additionally honours the gateway's
/// optional [`InflightDrain`] extension.
pub async fn stream_inflight(State(state): State<AppState>) -> Response {
    stream_inflight_response(state, None)
}

/// Drain-aware variant of [`stream_inflight`], wired by the admin router.
///
/// Identical HTTP behaviour, plus: when the gateway publishes an
/// [`InflightDrain`] request extension (see the module docs), the stream EOFs
/// as soon as the server starts draining instead of waiting for the in-flight
/// registry (owned by the router itself) to be dropped.
pub(crate) async fn stream_inflight_draining(
    State(state): State<AppState>,
    drain: Option<Extension<InflightDrain>>,
) -> Response {
    stream_inflight_response(state, drain.map(|Extension(drain)| drain))
}

/// Build the SSE response shared by both handlers.
fn stream_inflight_response(state: AppState, drain: Option<InflightDrain>) -> Response {
    let mut response =
        Sse::new(inflight_stream_inner(state.in_flight.subscribe(), drain)).into_response();
    // `Sse` already sets `Content-Type: text/event-stream` and a plain
    // `Cache-Control: no-cache`; the anti-buffering set below matches the
    // dispatch SSE responses (`no-transform` + `X-Accel-Buffering: no`) so an
    // intermediate proxy neither buffers nor re-compresses the frames.
    // `Connection: keep-alive` is deliberately absent — it is a hop-by-hop
    // header, which HTTP/2 forbids.
    let headers = response.headers_mut();
    headers.insert(
        header::CACHE_CONTROL,
        HeaderValue::from_static("no-cache, no-transform"),
    );
    headers.insert("x-accel-buffering", HeaderValue::from_static("no"));
    response
}

/// Encode one snapshot as an `event: inflight` frame.
pub fn inflight_event(snapshot: &InFlightSnapshot) -> Event {
    match Event::default().event(INFLIGHT_EVENT).json_data(snapshot) {
        Ok(event) => event,
        // `InFlightSnapshot` is numbers and strings only, so serialisation
        // cannot fail in practice. Degrading to a comment keeps the stream
        // alive instead of panicking inside `Stream::poll_next`.
        Err(_) => Event::default().comment("snapshot serialization failed"),
    }
}

/// Per-server shutdown signal for the in-flight observation stream.
///
/// The gateway holds the sender and flips it to `true` on the same signal
/// that starts `axum::serve`'s graceful shutdown (see `sag-gateway/src/main.rs`).
/// It is published as an `axum::Extension`, so the admin router keeps working
/// unchanged when it is absent (tests, embedders, `sag-router` consumers that
/// do not serve it themselves).
///
/// Only unbounded *observation* streams consult this handle; model responses
/// drain naturally by finishing their body.
#[derive(Clone, Debug)]
pub struct InflightDrain {
    rx: watch::Receiver<bool>,
}

impl InflightDrain {
    /// Build the handle from the receiving end of the gateway's signal.
    pub fn new(rx: watch::Receiver<bool>) -> Self {
        Self { rx }
    }

    /// Has the gateway already started draining?
    fn draining(&self) -> bool {
        *self.rx.borrow()
    }

    /// Resolve as soon as draining starts (immediately when it already has).
    ///
    /// A dropped sender counts as draining too: the serve future is gone, so
    /// nothing is serving this connection any more. Cancel-safe —
    /// `watch::Receiver::changed` is.
    async fn wait(&mut self) {
        if self.draining() {
            return;
        }
        let _ = self.rx.changed().await;
    }
}

/// The stream behind [`stream_inflight`]: current snapshot, then one frame per
/// change, with an idle heartbeat in between.
///
/// Without an [`InflightDrain`] the stream ends only when the registry's
/// sender is dropped — the historical behaviour (`sag-router` consumers that
/// build the admin router outside the gateway).
pub fn inflight_stream(
    rx: watch::Receiver<InFlightSnapshot>,
) -> impl Stream<Item = Result<Event, Infallible>> + Send + 'static {
    inflight_stream_inner(rx, None)
}

/// [`inflight_stream_inner`] with the production heartbeat period.
fn inflight_stream_inner(
    rx: watch::Receiver<InFlightSnapshot>,
    drain: Option<InflightDrain>,
) -> impl Stream<Item = Result<Event, Infallible>> + Send + 'static {
    inflight_stream_with(rx, drain, HEARTBEAT_INTERVAL)
}

/// [`inflight_stream_inner`] with an explicit heartbeat period (tests shrink
/// it).
fn inflight_stream_with(
    rx: watch::Receiver<InFlightSnapshot>,
    drain: Option<InflightDrain>,
    heartbeat: Duration,
) -> impl Stream<Item = Result<Event, Infallible>> + Send + 'static {
    stream::unfold(
        StreamState::Initial { rx, drain },
        move |state| async move {
            match state {
                // First poll: hand out the snapshot current at connect time.
                // `borrow_and_update` marks it as seen, so the following
                // `changed()` only wakes for *later* publications — the initial
                // frame can never be a stale duplicate.
                StreamState::Initial { mut rx, drain } => {
                    // A subscriber first polled *after* the signal gets a clean
                    // EOF: the connection is already being closed, so there is
                    // nothing to report.
                    if draining(&drain) {
                        return None;
                    }
                    let snapshot = rx.borrow_and_update().clone();
                    Some((
                        Ok(inflight_event(&snapshot)),
                        StreamState::Watching { rx, drain },
                    ))
                }
                StreamState::Watching { mut rx, mut drain } => {
                    let step = match drain.as_mut() {
                        // `biased` makes the drain check win whenever both are
                        // ready: a snapshot published in the same poll must not
                        // delay the (final) EOF behind an extra frame.
                        Some(drain) => tokio::select! {
                            biased;
                            _ = drain.wait() => None,
                            step = next_watch_step(&mut rx, heartbeat) => step,
                        },
                        None => next_watch_step(&mut rx, heartbeat).await,
                    };
                    match step {
                        Some(WatchStep::Snapshot(snapshot)) => Some((
                            Ok(inflight_event(&snapshot)),
                            StreamState::Watching { rx, drain },
                        )),
                        // Quiet for a whole heartbeat period: comment frame.
                        Some(WatchStep::Heartbeat) => Some((
                            Ok(Event::default().comment("ping")),
                            StreamState::Watching { rx, drain },
                        )),
                        // Draining, or the registry is gone (sender dropped): end
                        // the stream cleanly.
                        None => None,
                    }
                }
            }
        },
    )
}

/// Is a drain handle present *and* already flipped?
fn draining(drain: &Option<InflightDrain>) -> bool {
    drain.as_ref().is_some_and(InflightDrain::draining)
}

/// One step of a watching stream, ignoring the drain signal.
enum WatchStep {
    /// A new snapshot was published.
    Snapshot(InFlightSnapshot),
    /// The heartbeat period elapsed without a publication.
    Heartbeat,
}

/// Wait for the next snapshot, a heartbeat, or the registry's sender dying.
async fn next_watch_step(
    rx: &mut watch::Receiver<InFlightSnapshot>,
    heartbeat: Duration,
) -> Option<WatchStep> {
    match tokio::time::timeout(heartbeat, rx.changed()).await {
        Ok(Ok(())) => Some(WatchStep::Snapshot(rx.borrow_and_update().clone())),
        Ok(Err(_)) => None,
        Err(_) => Some(WatchStep::Heartbeat),
    }
}

/// Unfold state: emit the connect-time snapshot first, then watch for changes.
enum StreamState {
    Initial {
        rx: watch::Receiver<InFlightSnapshot>,
        drain: Option<InflightDrain>,
    },
    Watching {
        rx: watch::Receiver<InFlightSnapshot>,
        drain: Option<InflightDrain>,
    },
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use axum::body::Body;
    use http_body_util::BodyExt;
    use sag_state::InFlightRegistry;

    use super::*;

    /// Body of the SSE response built from `stream`, i.e. the bytes a client
    /// would actually receive (the encoded frames are not reachable otherwise:
    /// `Event::finalize` is private to axum).
    fn sse_body(stream: impl Stream<Item = Result<Event, Infallible>> + Send + 'static) -> Body {
        Sse::new(stream).into_response().into_body()
    }

    /// Read the next body frame as text, bounded by a short timeout.
    async fn next_frame(body: &mut Body) -> String {
        let frame = tokio::time::timeout(Duration::from_secs(1), body.frame())
            .await
            .expect("frame must arrive")
            .expect("stream must not end")
            .expect("stream must not error");
        String::from_utf8(frame.into_data().expect("data frame").to_vec()).unwrap()
    }

    /// Assert the body ends (no further frame) within the test bound.
    async fn assert_body_ends(body: &mut Body, msg: &str) {
        let next = tokio::time::timeout(Duration::from_secs(1), body.frame())
            .await
            .expect(msg);
        match next {
            None => {}
            Some(Ok(frame)) => panic!("{msg}: unexpected frame {frame:?}"),
            Some(Err(e)) => panic!("{msg}: body error {e}"),
        }
    }

    /// Public API compatibility: `stream_inflight` stays a **one-argument**
    /// handler. The drain-aware variant is a separate (crate-private) handler
    /// the admin router wires, so existing direct calls keep compiling and keep
    /// their historical behaviour (no drain extension ⇒ no drain termination).
    #[tokio::test]
    async fn public_stream_inflight_keeps_its_one_argument_signature() {
        use crate::test_utils::build_state;

        let state = build_state(std::collections::HashMap::new(), Vec::new()).await;
        // Explicitly the one-argument form — this call IS the compatibility
        // assertion (it must not need an `Extension` argument).
        let response = stream_inflight(State(state)).await;
        assert_eq!(
            response.headers()[header::CONTENT_TYPE],
            "text/event-stream"
        );

        let mut body = response.into_body();
        assert!(
            next_frame(&mut body).await.starts_with("event: inflight"),
            "the connect-time snapshot must still be delivered"
        );
    }

    #[tokio::test]
    async fn frame_encodes_event_name_and_json_payload() {
        let registry = Arc::new(InFlightRegistry::new());
        let guard = registry.acquire("gpt-4o");
        let mut body = sse_body(inflight_stream_with(
            registry.subscribe(),
            None,
            Duration::from_secs(60),
        ));

        assert_eq!(
            next_frame(&mut body).await,
            "event: inflight\ndata: {\"seq\":1,\"total\":1,\"routes\":[{\"model_name\":\"gpt-4o\",\"count\":1}]}\n\n",
        );
        drop(guard);
    }

    #[tokio::test]
    async fn stream_emits_connect_time_snapshot_then_changes() {
        let registry = Arc::new(InFlightRegistry::new());
        let mut body = sse_body(inflight_stream_with(
            registry.subscribe(),
            None,
            Duration::from_secs(60),
        ));

        let first = next_frame(&mut body).await;
        assert!(
            first.contains("data: {\"seq\":0,\"total\":0,\"routes\":[]}"),
            "first frame must be the empty connect-time snapshot, got {first:?}"
        );

        let guard = registry.acquire("gpt-4o");
        let second = next_frame(&mut body).await;
        assert!(
            second.contains("\"total\":1"),
            "acquire must publish a new snapshot, got {second:?}"
        );

        drop(guard);
        let third = next_frame(&mut body).await;
        assert!(
            third.contains("\"routes\":[]"),
            "release must publish an empty snapshot, got {third:?}"
        );
    }

    #[tokio::test]
    async fn stream_emits_heartbeat_comment_when_idle() {
        let registry = Arc::new(InFlightRegistry::new());
        let mut body = sse_body(inflight_stream_with(
            registry.subscribe(),
            None,
            Duration::from_millis(20),
        ));

        assert!(next_frame(&mut body).await.starts_with("event: inflight"));
        assert_eq!(
            next_frame(&mut body).await,
            ": ping\n\n",
            "an idle period must produce a heartbeat comment"
        );
    }

    #[tokio::test]
    async fn stream_ends_when_registry_is_dropped() {
        let registry = Arc::new(InFlightRegistry::new());
        let rx = registry.subscribe();
        let mut body = sse_body(inflight_stream_with(rx, None, Duration::from_secs(60)));

        let _ = next_frame(&mut body).await;
        drop(registry);
        let ended = tokio::time::timeout(Duration::from_secs(1), body.frame())
            .await
            .expect("dropping the registry must end the stream");
        assert!(ended.is_none(), "the stream must end, not hang");
    }

    /// The gateway's drain signal ends the stream even though the registry —
    /// and therefore its sender — is still alive (the production case: the
    /// router owns the registry, so waiting for it deadlocks the drain).
    #[tokio::test]
    async fn stream_ends_on_shutdown_signal_with_live_registry() {
        let registry = Arc::new(InFlightRegistry::new());
        let (drain_tx, drain_rx) = watch::channel(false);
        let mut body = sse_body(inflight_stream_with(
            registry.subscribe(),
            Some(InflightDrain::new(drain_rx)),
            // Longer than the test bound: only the signal can end the stream.
            Duration::from_secs(60),
        ));

        // While serving, the connect-time snapshot is delivered as usual.
        assert!(next_frame(&mut body).await.starts_with("event: inflight"));

        drain_tx.send(true).expect("drain receiver alive");
        assert_body_ends(
            &mut body,
            "the drain signal must EOF the stream, not emit another frame",
        )
        .await;
        // Still alive: the EOF came from the signal, not from a dropped sender.
        drop(registry);
    }

    /// A subscriber whose body is first polled after the signal already fired
    /// must get a clean EOF — no frame at all, not even the connect-time
    /// snapshot of a stream that is about to be closed.
    #[tokio::test]
    async fn stream_first_polled_after_shutdown_ends_without_a_frame() {
        let registry = Arc::new(InFlightRegistry::new());
        let guard = registry.acquire("gpt-4o");
        let (_drain_tx, drain_rx) = watch::channel(true);
        let mut body = sse_body(inflight_stream_with(
            registry.subscribe(),
            Some(InflightDrain::new(drain_rx)),
            Duration::from_secs(60),
        ));

        assert_body_ends(
            &mut body,
            "an already-draining subscriber must end immediately, with no frame",
        )
        .await;
        drop(guard);
    }

    /// A pending publication must not delay the EOF: the drain check is
    /// biased, so the stream ends instead of emitting one more snapshot.
    #[tokio::test]
    async fn pending_snapshot_does_not_outrun_the_drain_signal() {
        let registry = Arc::new(InFlightRegistry::new());
        let (drain_tx, drain_rx) = watch::channel(false);
        let mut body = sse_body(inflight_stream_with(
            registry.subscribe(),
            Some(InflightDrain::new(drain_rx)),
            Duration::from_secs(60),
        ));

        let _ = next_frame(&mut body).await;

        // Both arms are ready for the next poll: a new snapshot and the
        // drain signal.
        let guard = registry.acquire("gpt-4o");
        drain_tx.send(true).expect("drain receiver alive");
        assert_body_ends(
            &mut body,
            "the drain signal must win over a pending snapshot",
        )
        .await;
        drop(guard);
    }
}
