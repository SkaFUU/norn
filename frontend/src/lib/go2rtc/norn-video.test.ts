import { beforeAll, describe, expect, it, vi } from 'vitest';

// What the player uses of the browser, as far as these tests go.
class FakeElement extends EventTarget {
	getAttribute() {
		return null;
	}
}

interface Player {
	silent: boolean;
	mseCodecs: string;
	video: { srcObject: unknown; style: object; controls: boolean; play: () => Promise<void> };
	pc: unknown;
	pcState: number;
	ws: unknown;
	onpcvideo(video: unknown): void;
}

let NornVideo: new () => Player;

beforeAll(async () => {
	vi.stubGlobal('HTMLElement', FakeElement);
	vi.stubGlobal('WebSocket', { CONNECTING: 0, OPEN: 1, CLOSING: 2, CLOSED: 3 });
	vi.stubGlobal('customElements', {
		get: () => undefined,
		define: (_name: string, element: new () => Player) => (NornVideo = element)
	});
	await import('./norn-video.js');
});

/** WebRTC shows its first frame while MSE plays `mseCodecs`; whether WebRTC takes over. */
function takesOver(silent: boolean, mseCodecs: string, audioTracks = 0): boolean {
	const player = new NornVideo();
	player.silent = silent;
	player.mseCodecs = mseCodecs;
	player.video = { srcObject: null, style: {}, controls: false, play: () => Promise.resolve() };
	player.ws = { close: vi.fn() };
	player.pc = { close: vi.fn(), remoteDescription: { sdp: 'a=rtpmap:96 H264/90000' } };
	const stream = {
		getVideoTracks: () => [{}],
		getAudioTracks: () => Array.from({ length: audioTracks }, () => ({}))
	};
	player.onpcvideo({ srcObject: stream });
	const tookOver = player.video.srcObject === stream;
	expect(player.pcState).toBe(tookOver ? 1 : 3);
	expect(player.ws === null).toBe(tookOver); // MSE's connection ends only then
	return tookOver;
}

describe('the state after a stall', () => {
	it('is playing again once the time moves, even without a playing event', () => {
		const video = Object.assign(new FakeElement(), { style: {}, paused: false, readyState: 2 });
		vi.stubGlobal('document', { createElement: () => video });
		vi.stubGlobal('window', { navigator: { userAgent: '' } });
		const player = new NornVideo() as Player & EventTarget & { oninit(): void };
		Object.assign(player, { background: true, appendChild: () => undefined });
		const states: string[] = [];
		player.addEventListener('norn-state', (e) => states.push((e as CustomEvent).detail));
		player.oninit();

		video.dispatchEvent(new Event('playing'));
		video.dispatchEvent(new Event('waiting'));
		video.dispatchEvent(new Event('timeupdate')); // no frame to go on with yet
		expect(states).toEqual(['playing', 'connecting']);
		video.readyState = 4;
		video.dispatchEvent(new Event('timeupdate'));
		video.dispatchEvent(new Event('timeupdate')); // told once
		expect(states).toEqual(['playing', 'connecting', 'playing']);
	});
});

describe('WebRTC taking over from MSE', () => {
	it('stays with MSE when only that has the sound', () => {
		expect(takesOver(false, 'avc1.640033,mp4a.40.2')).toBe(false);
	});

	it('takes over in a silent player', () => {
		expect(takesOver(true, 'avc1.640033,mp4a.40.2')).toBe(true);
	});

	it('takes over as before when MSE has no sound, or WebRTC has it too', () => {
		expect(takesOver(false, 'avc1.640033')).toBe(true);
		expect(takesOver(false, 'avc1.640033,mp4a.40.2', 1)).toBe(true);
	});

	it('leaves H.265 to MSE when WebRTC only has H.264', () => {
		expect(takesOver(true, 'hvc1.1.6.L153.B0,mp4a.40.2')).toBe(false);
	});
});
