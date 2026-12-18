"use client";

// Live camera video through go2rtc (server/app/api/device_routes.py `stream`).
// Uses go2rtc's own player (lib/vendor/go2rtc/video-rtc.js): WebRTC first,
// MSE over the same WebSocket as fallback, with its built-in reconnects.
// The player is a custom element, so it is created on the client only.

import { useEffect, useRef, useState } from "react";

export type LiveMode = "connecting" | "WebRTC" | "MSE" | "error";

const TAG = "hesperus-video";

async function defineElement(): Promise<void> {
	if (customElements.get(TAG)) return;
	const { VideoRTC } = await import("@/lib/vendor/go2rtc/video-rtc.js");
	class HesperusVideo extends VideoRTC {
		constructor() {
			super();
			this.mode = "webrtc,mse";
			this.media = "video";
			this.background = true;
		}
		report(mode: LiveMode, detail = "") {
			this.dispatchEvent(
				new CustomEvent("livemode", { detail: { mode, detail } }),
			);
		}
		oninit() {
			super.oninit();
			this.video.style.objectFit = "contain";
			this.video.addEventListener("playing", () => {
				if (this.pc && this.pcState !== WebSocket.CLOSED) this.report("WebRTC");
			});
		}
		onconnect() {
			const started = super.onconnect();
			if (started) this.report("connecting");
			return started;
		}
		onopen() {
			const result = super.onopen();
			this.onmessage.hesperus = (msg: { type: string; value?: string }) => {
				if (msg.type === "mse") this.report("MSE");
				if (msg.type === "error") this.report("error", msg.value ?? "");
			};
			return result;
		}
		onpcvideo(ev: Event) {
			super.onpcvideo(ev);
			if (this.pcState !== WebSocket.CLOSED) this.report("WebRTC");
		}
	}
	if (!customElements.get(TAG)) customElements.define(TAG, HesperusVideo);
}

export default function GoLiveVideo({
	src,
	className,
	onMode,
}: {
	src: string | null;
	className?: string;
	onMode?: (mode: LiveMode, detail: string) => void;
}) {
	const host = useRef<HTMLDivElement>(null);
	const onModeRef = useRef(onMode);
	onModeRef.current = onMode;
	const [ready, setReady] = useState(false);

	useEffect(() => {
		defineElement()
			.then(() => setReady(true))
			.catch(() => onModeRef.current?.("error", "Video player failed to load"));
	}, []);

	useEffect(() => {
		if (!ready || !src || !host.current) return;
		const el = document.createElement(TAG) as HTMLElement & { src: string };
		el.style.display = "block";
		el.style.width = "100%";
		el.style.height = "100%";
		const listener = (e: Event) => {
			const { mode, detail } = (e as CustomEvent).detail;
			onModeRef.current?.(mode, detail);
		};
		el.addEventListener("livemode", listener);
		host.current.appendChild(el);
		el.src = src;
		return () => {
			el.removeEventListener("livemode", listener);
			el.remove();
		};
	}, [ready, src]);

	return <div ref={host} className={className} />;
}
