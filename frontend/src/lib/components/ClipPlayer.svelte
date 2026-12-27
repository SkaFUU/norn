<script lang="ts">
	// A recording's video with Norn's own controls: play, seek, speed, sound, fullscreen. They
	// hide while it plays and nobody moves. Fullscreen shows all of it, with what lies on top.
	import type { Snippet } from 'svelte';
	import { formatDuration } from '../format';
	import { playbackSpeed, setPlaybackSpeed, SPEEDS } from '../playback';
	import Play from '@lucide/svelte/icons/play';
	import Pause from '@lucide/svelte/icons/pause';
	import Volume2 from '@lucide/svelte/icons/volume-2';
	import VolumeX from '@lucide/svelte/icons/volume-x';
	import Maximize from '@lucide/svelte/icons/maximize';
	import Minimize from '@lucide/svelte/icons/minimize';

	let {
		src,
		length = null,
		time = $bindable(0),
		onmetadata,
		onended,
		children
	}: {
		src: string;
		/** Its length in seconds, for a file that doesn't say (one still being recorded). */
		length?: number | null;
		/** Where it is, in seconds. */
		time?: number;
		onmetadata?: (video: HTMLVideoElement) => void;
		onended?: () => void;
		/** Drawn over the picture (not over the bars beside it), under the controls. */
		children?: Snippet;
	} = $props();

	// Where the picture is in the player, which has another shape in fullscreen.
	let width = $state(16);
	let height = $state(9);
	let size = $state<[number, number]>([16, 9]);
	const frame = $derived.by(() => {
		const ratio = size[0] / size[1] / (width / height || 16 / 9);
		return ratio >= 1
			? `left:0;width:100%;top:${(100 - 100 / ratio) / 2}%;height:${100 / ratio}%`
			: `top:0;height:100%;left:${(100 - 100 * ratio) / 2}%;width:${100 * ratio}%`;
	});

	const HIDE_AFTER = 2500;
	const SKIP = 5; // seconds an arrow key skips

	let box: HTMLDivElement;
	let video: HTMLVideoElement;
	let paused = $state(true);
	let muted = $state(false);
	let full = $state(false);
	let fileLength = $state(NaN);
	let speed = $state(playbackSpeed());
	const end = $derived(Number.isFinite(fileLength) ? fileLength : (length ?? 0));

	let awake = $state(true);
	let timer: ReturnType<typeof setTimeout> | undefined;
	const shown = $derived(awake || paused);
	function wake() {
		awake = true;
		clearTimeout(timer);
		timer = setTimeout(() => (awake = false), HIDE_AFTER);
	}
	$effect(() => {
		wake();
		return () => clearTimeout(timer);
	});

	// A new source starts at the default rate, so both are set.
	$effect(() => {
		video.defaultPlaybackRate = video.playbackRate = speed;
	});
	function choose(value: number) {
		speed = value;
		setPlaybackSpeed(value);
	}

	function toggle() {
		if (video.paused) video.play().catch(() => {});
		else video.pause();
	}
	function seekTo(seconds: number) {
		time = video.currentTime = Math.min(Math.max(seconds, 0), end || seconds);
	}

	// On a touch screen the first tap only brings the controls back.
	let wokeUp = false;
	function pointerdown(e: PointerEvent) {
		wokeUp = e.pointerType === 'touch' && !shown;
		wake();
	}
	function tap() {
		if (!wokeUp) toggle();
		wokeUp = false;
	}

	function fullscreen() {
		if (document.fullscreenElement) document.exitFullscreen();
		else if (box.requestFullscreen) box.requestFullscreen();
		// iPhones only show the video itself in fullscreen, with their own controls.
		else
			(
				video as HTMLVideoElement & { webkitEnterFullscreen?: () => void }
			).webkitEnterFullscreen?.();
	}

	function keydown(e: KeyboardEvent) {
		if (e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
		const target = e.target as Element;
		if (target.closest('select')) return;
		if (e.key === 'ArrowLeft') seekTo(video.currentTime - SKIP);
		else if (e.key === 'ArrowRight') seekTo(video.currentTime + SKIP);
		else if (e.key === ' ' && !target.closest('button')) toggle();
		else if (e.key === 'f') fullscreen();
		else return;
		e.preventDefault();
		e.stopPropagation(); // the dialog's arrow keys go to the next clip
		wake();
	}
</script>

<svelte:document onfullscreenchange={() => (full = document.fullscreenElement === box)} />

<!-- svelte-ignore a11y_no_noninteractive_element_interactions, a11y_no_noninteractive_tabindex -->
<div
	bind:this={box}
	bind:clientWidth={width}
	bind:clientHeight={height}
	role="group"
	aria-label="Video player"
	tabindex="0"
	class="relative w-full overflow-hidden bg-black outline-none {full
		? 'h-full'
		: 'aspect-video'} {shown ? '' : 'cursor-none'}"
	onpointermove={wake}
	onfocusin={wake}
	onkeydown={keydown}
>
	<!-- svelte-ignore a11y_media_has_caption, a11y_click_events_have_key_events, a11y_no_noninteractive_element_interactions -->
	<video
		bind:this={video}
		{src}
		bind:muted
		autoplay
		playsinline
		onpointerdown={pointerdown}
		onclick={tap}
		ondblclick={fullscreen}
		onplay={() => (paused = false)}
		onpause={() => (paused = true)}
		onloadedmetadata={() => {
			if (video.videoWidth && video.videoHeight) size = [video.videoWidth, video.videoHeight];
			onmetadata?.(video);
		}}
		ondurationchange={() => (fileLength = video.duration)}
		ontimeupdate={() => (time = video.currentTime)}
		onseeked={() => (time = video.currentTime)}
		{onended}
		class="absolute inset-0 h-full w-full"
	></video>
	{#if children}
		<div class="pointer-events-none absolute" style={frame}>{@render children()}</div>
	{/if}
	<div
		class="absolute inset-x-0 bottom-0 flex items-center gap-1 bg-linear-to-t from-black/75 to-transparent px-2 pt-8 pb-2 text-white transition-opacity duration-200 sm:gap-2 sm:px-3 {shown
			? ''
			: 'pointer-events-none opacity-0'}"
	>
		<button
			type="button"
			class="player-btn"
			onclick={toggle}
			aria-label={paused ? 'Play' : 'Pause'}
			title={paused ? 'Play (space)' : 'Pause (space)'}
			>{#if paused}<Play class="size-5 fill-current" />{:else}<Pause
					class="size-5 fill-current"
				/>{/if}</button
		>
		<span class="shrink-0 text-xs tabular-nums"
			>{formatDuration(Math.floor(time))}{#if end}<span class="ml-1 text-white/60"
					>/ {formatDuration(end)}</span
				>{/if}</span
		>
		<input
			type="range"
			class="player-seek min-w-0 flex-1"
			min="0"
			max={end || 1}
			step="any"
			value={time}
			disabled={!end}
			oninput={(e) => seekTo(e.currentTarget.valueAsNumber)}
			aria-label="Position"
			aria-valuetext={formatDuration(time)}
			style="--at: {end ? Math.min(100, (100 * time) / end) : 0}%"
		/>
		<select
			class="h-9 shrink-0 cursor-pointer appearance-none rounded-lg bg-white/15 px-2.5 text-center text-xs font-semibold tabular-nums transition hover:bg-white/25"
			aria-label="Playback speed"
			title="Playback speed"
			value={speed}
			onchange={(e) => choose(Number(e.currentTarget.value))}
		>
			{#each SPEEDS as s (s)}<option value={s} class="bg-surface text-text">{s}×</option>{/each}
		</select>
		<button
			type="button"
			class="player-btn"
			onclick={() => (muted = !muted)}
			aria-label={muted ? 'Sound on' : 'Sound off'}
			title={muted ? 'Sound on' : 'Sound off'}
			>{#if muted}<VolumeX class="size-5" />{:else}<Volume2 class="size-5" />{/if}</button
		>
		<button
			type="button"
			class="player-btn"
			onclick={fullscreen}
			aria-label={full ? 'Leave fullscreen' : 'Fullscreen'}
			title={full ? 'Leave fullscreen (f)' : 'Fullscreen (f)'}
			>{#if full}<Minimize class="size-5" />{:else}<Maximize class="size-5" />{/if}</button
		>
	</div>
</div>

<style>
	.player-btn {
		display: inline-flex;
		width: 2.25rem;
		height: 2.25rem;
		flex-shrink: 0;
		align-items: center;
		justify-content: center;
		border-radius: 0.5rem;
		transition: background-color 0.15s;
	}
	.player-btn:hover {
		background: rgb(255 255 255 / 0.2);
	}
	.player-seek {
		height: 1.5rem;
		appearance: none;
		background:
			linear-gradient(var(--accent), var(--accent)) left / var(--at) 4px no-repeat,
			linear-gradient(rgb(255 255 255 / 0.3), rgb(255 255 255 / 0.3)) left / 100% 4px no-repeat;
		cursor: pointer;
	}
	.player-seek::-webkit-slider-thumb {
		appearance: none;
		width: 14px;
		height: 14px;
		border-radius: 50%;
		background: white;
	}
	.player-seek::-moz-range-thumb {
		width: 14px;
		height: 14px;
		border: 0;
		border-radius: 50%;
		background: white;
	}
</style>
