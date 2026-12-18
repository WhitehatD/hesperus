"use client";

// Plays /api/devices/{id}/live: the camera's own H.264 remuxed to fragmented MP4
// by the server (server/app/devices/live.py). Media Source Extensions append the
// fragments as they arrive; playback is kept pinned near the live edge. On any
// stall or error the stream is reopened.

import { type RefObject, useEffect, useState } from "react";

const MAX_LAG_S = 1.5;
const STALL_MS = 6000;

export type LiveVideoState = "idle" | "connecting" | "playing" | "error";

export function useLiveVideo(
	video: RefObject<HTMLVideoElement | null>,
	url: string | null,
): { state: LiveVideoState; error: string } {
	const [state, setState] = useState<LiveVideoState>("idle");
	const [error, setError] = useState("");
	const [attempt, setAttempt] = useState(0);

	// biome-ignore lint/correctness/useExhaustiveDependencies: attempt re-runs the effect to reconnect
	useEffect(() => {
		const el = video.current;
		if (!el || !url) {
			setState("idle");
			return;
		}
		if (typeof MediaSource === "undefined") {
			setState("error");
			setError(
				"This browser cannot play live video (no Media Source Extensions).",
			);
			return;
		}
		const abort = new AbortController();
		const media = new MediaSource();
		const objectUrl = URL.createObjectURL(media);
		let lastData = Date.now();
		let retry: ReturnType<typeof setTimeout> | undefined;
		el.src = objectUrl;
		setState("connecting");

		const fail = (message: string) => {
			if (abort.signal.aborted) return;
			setState("error");
			setError(message);
			abort.abort();
			retry = setTimeout(() => setAttempt((a) => a + 1), 2000);
		};

		const watchdog = setInterval(() => {
			if (Date.now() - lastData > STALL_MS)
				fail("Video stalled, reconnecting…");
		}, 1000);

		media.addEventListener(
			"sourceopen",
			async () => {
				try {
					const res = await fetch(url, {
						signal: abort.signal,
						cache: "no-store",
					});
					if (!res.ok || !res.body) {
						const body = await res.text().catch(() => "");
						let detail = `HTTP ${res.status}`;
						try {
							detail = JSON.parse(body).detail ?? detail;
						} catch {}
						fail(detail);
						return;
					}
					const codec = res.headers.get("X-Codec") || "avc1.42001F";
					const sb = media.addSourceBuffer(`video/mp4; codecs="${codec}"`);
					sb.mode = "segments";
					const queue: Uint8Array[] = [];
					const pump = () => {
						if (
							sb.updating ||
							queue.length === 0 ||
							media.readyState !== "open"
						)
							return;
						// keep about 10 s of buffer, drop the rest
						const b = sb.buffered;
						if (b.length && el.currentTime - b.start(0) > 20) {
							sb.remove(b.start(0), el.currentTime - 10);
							return;
						}
						const total = queue.reduce((n, c) => n + c.length, 0);
						const merged = new Uint8Array(total);
						let off = 0;
						for (const c of queue) {
							merged.set(c, off);
							off += c.length;
						}
						queue.length = 0;
						sb.appendBuffer(merged);
					};
					sb.addEventListener("updateend", () => {
						const b = sb.buffered;
						if (b.length) {
							const end = b.end(b.length - 1);
							if (end - el.currentTime > MAX_LAG_S) el.currentTime = end - 0.2;
							if (el.paused) el.play().catch(() => {});
						}
						pump();
					});
					const reader = res.body.getReader();
					setState("playing");
					setError("");
					for (;;) {
						const { done, value } = await reader.read();
						if (done) break;
						lastData = Date.now();
						queue.push(value);
						pump();
					}
					fail("Stream ended, reconnecting…");
				} catch (e) {
					if (!abort.signal.aborted)
						fail(e instanceof Error ? e.message : "Video error");
				}
			},
			{ once: true },
		);

		return () => {
			abort.abort();
			clearInterval(watchdog);
			if (retry) clearTimeout(retry);
			el.removeAttribute("src");
			el.load();
			URL.revokeObjectURL(objectUrl);
		};
	}, [video, url, attempt]);

	return { state, error };
}
