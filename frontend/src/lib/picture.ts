/** Where a picture of this shape (width over height) lies in a box that shows all of it, centered
 * (object-fit: contain), as CSS for an element on top: without the black bars beside it. */
export function pictureFrame(aspect: number, width: number, height: number): string {
	const ratio = width && height ? (aspect * height) / width : 1;
	return ratio >= 1
		? `left:0;width:100%;top:${(100 - 100 / ratio) / 2}%;height:${100 / ratio}%`
		: `top:0;height:100%;left:${(100 - 100 * ratio) / 2}%;width:${100 * ratio}%`;
}
