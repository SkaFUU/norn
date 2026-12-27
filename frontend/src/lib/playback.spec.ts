import { afterEach, describe, expect, it, vi } from 'vitest';
import { DEFAULT_SPEED, playbackSpeed, setPlaybackSpeed } from './playback';

describe('playback speed', () => {
	afterEach(() => vi.unstubAllGlobals());

	it('is fast until chosen, then as chosen', () => {
		const kept = new Map<string, string>();
		vi.stubGlobal('localStorage', {
			getItem: (k: string) => kept.get(k) ?? null,
			setItem: (k: string, v: string) => kept.set(k, v)
		});
		expect(playbackSpeed()).toBe(DEFAULT_SPEED);
		setPlaybackSpeed(1);
		expect(playbackSpeed()).toBe(1);
		setPlaybackSpeed(77); // not one of ours
		expect(playbackSpeed()).toBe(DEFAULT_SPEED);
	});
});
