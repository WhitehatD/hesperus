"use client";

// Live view and controls for a server-managed camera (server/app/devices).
// Video is the camera's own 1280x720 H.264, passed through by the server
// untouched (see useLiveVideo); captures use the camera's full-resolution
// snapshot and go into the gallery and analysis pipeline.

import { useCallback, useEffect, useRef, useState } from "react";
import buttons from "@/components/common/buttons.module.css";
import {
	type CameraDevice,
	cameraCapture,
	cameraGotoPreset,
	cameraMove,
	cameraPresets,
	cameraSavePreset,
} from "@/lib/api-client";
import styles from "./LiveCamera.module.css";
import { useLiveVideo } from "./useLiveVideo";

type Direction = "left" | "right" | "up" | "down";
const KEYS: Record<string, Direction> = {
	ArrowLeft: "left",
	ArrowRight: "right",
	ArrowUp: "up",
	ArrowDown: "down",
};

function detail(e: unknown): string {
	if (!(e instanceof Error)) return "Request failed";
	try {
		const parsed = JSON.parse(e.message);
		return typeof parsed.detail === "string" ? parsed.detail : e.message;
	} catch {
		return e.message;
	}
}

export default function LiveCamera({
	camera,
	apiBase,
}: {
	camera: CameraDevice;
	apiBase: string;
}) {
	const online = camera.state === "online";
	const videoRef = useRef<HTMLVideoElement>(null);
	const video = useLiveVideo(
		videoRef,
		online ? `${apiBase}/api/devices/${camera.id}/live` : null,
	);
	const [busy, setBusy] = useState<string | null>(null);
	const [note, setNote] = useState("");
	const [steps, setSteps] = useState(1);
	const [presets, setPresets] = useState<Record<string, string>>({});
	const [preset, setPreset] = useState("");
	const [viewName, setViewName] = useState("");
	const streaming = video.state === "playing";

	const run = useCallback(
		async (label: string, fn: () => Promise<string | undefined>) => {
			setBusy(label);
			try {
				setNote((await fn()) ?? "");
			} catch (e) {
				setNote(`${label} failed: ${detail(e)}`);
			} finally {
				setBusy(null);
			}
		},
		[],
	);

	useEffect(() => {
		if (!online) return;
		cameraPresets(apiBase, camera.id)
			.then((p) => {
				setPresets(p);
				setPreset((cur) => cur || Object.keys(p)[0] || "");
			})
			.catch(() => {});
	}, [online, apiBase, camera.id]);

	const move = useCallback(
		(dir: Direction) => {
			if (!online || busy) return;
			run("Move", async () => {
				const r = await cameraMove(apiBase, camera.id, dir, steps);
				return r.moved
					? `Moved ${dir}`
					: `Can't move ${dir}: the camera is at its ${dir === "left" || dir === "right" ? "pan" : "tilt"} limit`;
			});
		},
		[online, busy, run, apiBase, camera.id, steps],
	);

	useEffect(() => {
		const onKey = (e: KeyboardEvent) => {
			const dir = KEYS[e.key];
			if (!dir || e.repeat || e.altKey || e.ctrlKey || e.metaKey) return;
			if (
				(e.target as HTMLElement).closest(
					"input, textarea, select, [contenteditable]",
				)
			)
				return;
			e.preventDefault();
			move(dir);
		};
		window.addEventListener("keydown", onKey);
		return () => window.removeEventListener("keydown", onKey);
	}, [move]);

	return (
		<div className={styles.live}>
			<div className={styles.viewport}>
				{/* biome-ignore lint/a11y/useMediaCaption: live camera video, no audio */}
				<video
					ref={videoRef}
					className={styles.frame}
					muted
					playsInline
					autoPlay
				/>
				{(!online || !streaming) && (
					<div className={styles.overlay}>
						{!online
							? camera.state === "error"
								? camera.last_error || "Camera error"
								: "Camera offline"
							: video.state === "error"
								? video.error || "Reconnecting video…"
								: "Starting video…"}
					</div>
				)}
				<div className={styles.tag}>
					{camera.name}
					{streaming && camera.live?.width
						? ` · ${camera.live.width}×${camera.live.height} · ${camera.live.fps} fps`
						: ""}
				</div>
			</div>

			<div className={styles.controls}>
				<fieldset className={styles.pad} aria-label="Pan and tilt">
					<button
						type="button"
						disabled={!online || !!busy}
						onClick={() => move("up")}
					>
						▲
					</button>
					<div className={styles.padRow}>
						<button
							type="button"
							disabled={!online || !!busy}
							onClick={() => move("left")}
						>
							◀
						</button>
						<select
							aria-label="Step size"
							value={steps}
							onChange={(e) => setSteps(Number(e.target.value))}
						>
							<option value={1}>1×</option>
							<option value={2}>2×</option>
							<option value={3}>3×</option>
						</select>
						<button
							type="button"
							disabled={!online || !!busy}
							onClick={() => move("right")}
						>
							▶
						</button>
					</div>
					<button
						type="button"
						disabled={!online || !!busy}
						onClick={() => move("down")}
					>
						▼
					</button>
				</fieldset>

				<div className={styles.side}>
					<div className={styles.row}>
						<select
							aria-label="Saved views"
							value={preset}
							onChange={(e) => setPreset(e.target.value)}
							disabled={!online}
						>
							{Object.keys(presets).length === 0 && (
								<option value="">No saved views</option>
							)}
							{Object.entries(presets).map(([slot, name]) => (
								<option key={slot} value={slot}>
									{name}
								</option>
							))}
						</select>
						<button
							type="button"
							className={`${buttons.btn} ${buttons.btnSecondary}`}
							disabled={!online || !!busy || !preset}
							onClick={() =>
								run("Go to view", async () => {
									await cameraGotoPreset(apiBase, camera.id, preset);
									return `Going to ${presets[preset]}`;
								})
							}
						>
							Go
						</button>
					</div>
					<div className={styles.row}>
						<input
							aria-label="New view name"
							placeholder="Save view as…"
							maxLength={14}
							value={viewName}
							disabled={!online}
							onChange={(e) => setViewName(e.target.value)}
						/>
						<button
							type="button"
							className={`${buttons.btn} ${buttons.btnSecondary}`}
							disabled={
								!online || !!busy || !/^[A-Za-z0-9_]{1,14}$/.test(viewName)
							}
							onClick={() =>
								run("Save view", async () => {
									setPresets(
										await cameraSavePreset(apiBase, camera.id, viewName),
									);
									const saved = viewName;
									setViewName("");
									return `Saved ${saved}`;
								})
							}
						>
							Save
						</button>
					</div>
					<button
						type="button"
						className={`${buttons.btn} ${buttons.btnPrimary}`}
						disabled={!online || !!busy}
						onClick={() =>
							run("Capture", async () => {
								const id = await cameraCapture(apiBase, camera.id);
								return `Full-resolution capture #${id} sent to the gallery`;
							})
						}
					>
						{busy === "Capture" ? "Capturing…" : "Capture to gallery"}
					</button>
				</div>
			</div>
			<p className={styles.note} role="status">
				{busy && busy !== "Capture"
					? `${busy}…`
					: note || "Arrow keys pan and tilt."}
			</p>
		</div>
	);
}
