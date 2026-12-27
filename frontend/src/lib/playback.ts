// How fast recordings play: the choice is this browser's, for all of them.
import { readStored, writeStored } from './stored';

export const SPEEDS = [0.5, 1, 1.5, 2, 4, 8];
/** Clips are mostly waiting for something to happen. */
export const DEFAULT_SPEED = 2;
const KEY = 'norn-playback-speed';

export function playbackSpeed(): number {
	const speed = Number(readStored(KEY));
	return SPEEDS.includes(speed) ? speed : DEFAULT_SPEED;
}

export function setPlaybackSpeed(speed: number) {
	writeStored(KEY, String(speed));
}
