// Types for the vendored go2rtc player (video-rtc.js), only what Hesperus uses.
export class VideoRTC extends HTMLElement {
	mode: string;
	media: string;
	background: boolean;
	video: HTMLVideoElement;
	pc: RTCPeerConnection | null;
	pcState: number;
	onmessage: Record<string, (msg: { type: string; value?: string }) => void>;
	src: string;
	oninit(): void;
	onconnect(): boolean;
	onopen(): void;
	onpcvideo(ev: Event): void;
}
