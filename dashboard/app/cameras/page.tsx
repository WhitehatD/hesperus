"use client";

// Cameras managed by the server (server/app/devices). Each one runs the Hesperus
// device agent and keeps an outbound tunnel to the server's device gateway, so
// everything here goes browser -> server -> tunnel -> camera. No camera address,
// port forward or password ever reaches the browser.
//
// Adding a camera: name it here, copy the adoption code, paste it into the
// camera's own page (/cgi-bin/hesperus.cgi?action=adopt&code=...) once from the
// local network. The code expires after an hour and works once.

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import buttons from "@/components/common/buttons.module.css";
import ConfirmDialog from "@/components/common/ConfirmDialog";
import {
	type CameraDevice,
	cameraCapture,
	cameraGotoPreset,
	cameraMove,
	cameraPresets,
	cameraSavePreset,
	cameraSnapshotUrl,
	createCamera,
	deleteCamera,
	listCameras,
	renewAdoption,
	updateCamera,
} from "@/lib/api-client";
import styles from "./page.module.css";

const API = process.env.NEXT_PUBLIC_API_URL || "";
const STATE_LABEL: Record<CameraDevice["state"], string> = {
	pending: "Waiting for adoption",
	offline: "Offline",
	connected: "Connecting",
	online: "Online",
	error: "Error",
};

function message(e: unknown): string {
	if (!(e instanceof Error)) return "Request failed";
	try {
		const parsed = JSON.parse(e.message);
		return typeof parsed.detail === "string" ? parsed.detail : e.message;
	} catch {
		return e.message;
	}
}

function CameraPanel({
	camera,
	onChanged,
}: {
	camera: CameraDevice;
	onChanged: () => void;
}) {
	const [bust, setBust] = useState(Date.now());
	const [busy, setBusy] = useState(false);
	const [note, setNote] = useState("");
	const [steps, setSteps] = useState(1);
	const [presets, setPresets] = useState<Record<string, string>>({});
	const [preset, setPreset] = useState("");
	const [viewName, setViewName] = useState("");
	const [password, setPassword] = useState("");
	const [confirmDelete, setConfirmDelete] = useState(false);
	const [code, setCode] = useState<string | null>(null);
	const live = camera.state === "online";

	const run = useCallback(async (label: string, fn: () => Promise<unknown>) => {
		setBusy(true);
		setNote(`${label}…`);
		try {
			await fn();
			setNote(`${label}: done`);
		} catch (e) {
			setNote(`${label}: ${message(e)}`);
		} finally {
			setBusy(false);
		}
	}, []);

	useEffect(() => {
		if (!live) return;
		const t = setInterval(() => setBust(Date.now()), 2000);
		cameraPresets(API, camera.id)
			.then((p) => {
				setPresets(p);
				setPreset((cur) => cur || Object.keys(p)[0] || "");
			})
			.catch(() => {});
		return () => clearInterval(t);
	}, [live, camera.id]);

	const move = (dir: "left" | "right" | "up" | "down") =>
		run(`Move ${dir}`, async () => {
			await cameraMove(API, camera.id, dir, steps);
			setBust(Date.now());
		});

	return (
		<section className={styles.camera}>
			<header className={styles.cameraHeader}>
				<div>
					<h2 className={styles.cameraName}>
						{camera.name}
						{camera.primary && (
							<span className={styles.badge}>Agent camera</span>
						)}
					</h2>
					<div className={styles.meta}>
						D-Link DCS-5222L
						{camera.last_seen &&
							` · seen ${new Date(camera.last_seen).toLocaleTimeString()}`}
					</div>
				</div>
				<span className={`${styles.state} ${styles[camera.state]}`}>
					{STATE_LABEL[camera.state]}
				</span>
			</header>

			{camera.status === "pending" ? (
				<div className={styles.adopt}>
					<p>
						Open the camera&apos;s adoption page from the same network as the
						camera and paste this code. It works once and expires after an hour.
					</p>
					{code ? (
						<textarea className={styles.code} readOnly value={code} rows={3} />
					) : (
						<button
							type="button"
							className={`${buttons.btn} ${buttons.btnSecondary}`}
							disabled={busy}
							onClick={() =>
								run("New adoption code", async () => {
									setCode((await renewAdoption(API, camera.id)).adoption_code);
								})
							}
						>
							Show a new adoption code
						</button>
					)}
				</div>
			) : (
				<>
					<div className={styles.viewport}>
						{live ? (
							// biome-ignore lint/performance/noImgElement: live camera frames, not static assets
							<img
								src={cameraSnapshotUrl(API, camera.id, bust)}
								alt={`${camera.name} live`}
								className={styles.frame}
							/>
						) : (
							<div className={styles.placeholder}>
								{camera.state === "error"
									? camera.last_error || "Camera error"
									: camera.has_login
										? "Waiting for the camera to connect"
										: "Set the camera login below"}
							</div>
						)}
					</div>

					<div className={styles.controls}>
						<div className={styles.pad}>
							<button
								type="button"
								disabled={!live || busy}
								onClick={() => move("up")}
							>
								▲
							</button>
							<div>
								<button
									type="button"
									disabled={!live || busy}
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
									disabled={!live || busy}
									onClick={() => move("right")}
								>
									▶
								</button>
							</div>
							<button
								type="button"
								disabled={!live || busy}
								onClick={() => move("down")}
							>
								▼
							</button>
						</div>

						<div className={styles.group}>
							<select
								aria-label="Saved views"
								value={preset}
								onChange={(e) => setPreset(e.target.value)}
								disabled={!live}
							>
								{Object.entries(presets).map(([slot, name]) => (
									<option key={slot} value={slot}>
										{name}
									</option>
								))}
							</select>
							<button
								type="button"
								className={`${buttons.btn} ${buttons.btnSecondary}`}
								disabled={!live || busy || !preset}
								onClick={() =>
									run("Go to view", () =>
										cameraGotoPreset(API, camera.id, preset),
									)
								}
							>
								Go to view
							</button>
							<input
								aria-label="New view name"
								placeholder="New view"
								maxLength={14}
								pattern="[A-Za-z0-9_]{1,14}"
								value={viewName}
								disabled={!live}
								onChange={(e) => setViewName(e.target.value)}
							/>
							<button
								type="button"
								className={`${buttons.btn} ${buttons.btnSecondary}`}
								disabled={
									!live || busy || !/^[A-Za-z0-9_]{1,14}$/.test(viewName)
								}
								onClick={() =>
									run("Save view", async () => {
										setPresets(
											await cameraSavePreset(API, camera.id, viewName),
										);
										setViewName("");
									})
								}
							>
								Save view
							</button>
						</div>

						<button
							type="button"
							className={`${buttons.btn} ${buttons.btnPrimary}`}
							disabled={!live || busy}
							onClick={() =>
								run("Capture", async () => {
									const id = await cameraCapture(API, camera.id);
									setNote(`Capture: task #${id} sent to analysis`);
								})
							}
						>
							Capture to gallery
						</button>
					</div>
				</>
			)}

			{note && <p className={styles.note}>{note}</p>}

			<details className={styles.settings}>
				<summary>Settings</summary>
				<form
					className={styles.loginRow}
					onSubmit={(e) => {
						e.preventDefault();
						if (!password) return;
						run("Save login", async () => {
							await updateCamera(API, camera.id, { password });
							setPassword("");
							onChanged();
						});
					}}
				>
					<input
						type="password"
						autoComplete="new-password"
						placeholder={
							camera.has_login
								? "Camera password (stored)"
								: "Camera admin password"
						}
						value={password}
						onChange={(e) => setPassword(e.target.value)}
					/>
					<button
						type="submit"
						className={`${buttons.btn} ${buttons.btnSecondary}`}
						disabled={busy || !password}
					>
						Save login
					</button>
				</form>
				<div className={styles.group}>
					{!camera.primary && (
						<button
							type="button"
							className={`${buttons.btn} ${buttons.btnSecondary}`}
							disabled={busy}
							onClick={() =>
								run("Make agent camera", async () => {
									await updateCamera(API, camera.id, { primary: true });
									onChanged();
								})
							}
						>
							Use for agent captures
						</button>
					)}
					<button
						type="button"
						className={`${buttons.btn} ${buttons.btnDanger}`}
						disabled={busy}
						onClick={() => setConfirmDelete(true)}
					>
						Remove camera
					</button>
				</div>
				{camera.fingerprint && (
					<p className={styles.fingerprint}>Key {camera.fingerprint}</p>
				)}
			</details>

			<ConfirmDialog
				open={confirmDelete}
				title={`Remove ${camera.name}?`}
				message="The server closes its tunnel and tells the camera to forget this server. Adopting it again needs a new code."
				confirmLabel="Remove"
				onCancel={() => setConfirmDelete(false)}
				onConfirm={() => {
					setConfirmDelete(false);
					run("Remove", async () => {
						await deleteCamera(API, camera.id);
						onChanged();
					});
				}}
			/>
		</section>
	);
}

export default function CamerasPage() {
	const [cameras, setCameras] = useState<CameraDevice[] | null>(null);
	const [error, setError] = useState("");
	const [name, setName] = useState("");
	const [newCode, setNewCode] = useState<{ name: string; code: string } | null>(
		null,
	);

	const load = useCallback(() => {
		listCameras(API)
			.then((c) => {
				setCameras(c);
				setError("");
			})
			.catch((e) => setError(message(e)));
	}, []);

	useEffect(() => {
		load();
		const t = setInterval(load, 5000);
		return () => clearInterval(t);
	}, [load]);

	return (
		<main className={styles.page}>
			<header className={styles.header}>
				<div>
					<Link href="/" className={styles.back}>
						← Dashboard
					</Link>
					<h1 className={styles.title}>Cameras</h1>
				</div>
				<form
					className={styles.add}
					onSubmit={(e) => {
						e.preventDefault();
						if (!name.trim()) return;
						createCamera(API, name.trim())
							.then((r) => {
								setNewCode({ name: r.device.name, code: r.adoption_code });
								setName("");
								load();
							})
							.catch((err) => setError(message(err)));
					}}
				>
					<input
						placeholder="New camera name"
						value={name}
						maxLength={64}
						onChange={(e) => setName(e.target.value)}
					/>
					<button
						type="submit"
						className={`${buttons.btn} ${buttons.btnPrimary}`}
					>
						Add camera
					</button>
				</form>
			</header>

			{error && <p className={styles.error}>{error}</p>}
			{newCode && (
				<div className={styles.adopt}>
					<p>
						Adoption code for <strong>{newCode.name}</strong>. Paste it into the
						camera&apos;s adoption page. It works once and expires in an hour.
					</p>
					<textarea
						className={styles.code}
						readOnly
						value={newCode.code}
						rows={3}
					/>
				</div>
			)}

			{cameras === null ? (
				<p className={styles.empty}>Loading…</p>
			) : cameras.length === 0 ? (
				<p className={styles.empty}>
					No cameras yet. Add one to get its adoption code.
				</p>
			) : (
				cameras.map((c) => (
					<CameraPanel key={c.id} camera={c} onChanged={load} />
				))
			)}
		</main>
	);
}
