import { describe, expect, it } from 'vitest';
import { pictureFrame } from './picture';

describe('the picture in its box', () => {
	it('fills a box of its shape, or one not measured yet', () => {
		expect(pictureFrame(2, 200, 100)).toBe('left:0;width:100%;top:0%;height:100%');
		expect(pictureFrame(2, 0, 0)).toBe('left:0;width:100%;top:0%;height:100%');
	});
	it('has bars above and below in a tall box (a phone in fullscreen)', () => {
		expect(pictureFrame(2, 100, 200)).toBe('left:0;width:100%;top:37.5%;height:25%');
	});
	it('has bars left and right in a wide box', () => {
		expect(pictureFrame(1, 200, 100)).toBe('top:0;height:100%;left:25%;width:50%');
	});
});
